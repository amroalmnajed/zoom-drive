from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import config

log = logging.getLogger("zoom_to_drive")


class StateStore:
    """Atomic recording state store with backward-compatible destination records."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, dict] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
                else:
                    log.error("State file %s is not a JSON object; refusing to overwrite it.", path)
                    raise ValueError("processed state must be a JSON object")
            except (json.JSONDecodeError, OSError) as exc:
                log.error("Could not read %s (%s); refusing unsafe empty-state writes.", path, exc)
                raise

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str) -> dict | None:
        entry = self._data.get(key)
        return dict(entry) if isinstance(entry, dict) else None

    def get_destination(self, key: str, destination_key: str) -> dict | None:
        entry = self._data.get(key, {})
        destinations = entry.get("_destinations", {}) if isinstance(entry, dict) else {}
        dest = destinations.get(destination_key) if isinstance(destinations, dict) else None
        return dict(dest) if isinstance(dest, dict) else None

    def should_hide(self, key: str) -> bool:
        """Hide legacy completed entries or recordings whose known destinations are all verified."""
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return False
        destinations = entry.get("_destinations")
        expected = entry.get("_expected_grades", [])
        if isinstance(destinations, dict) and any(
            not isinstance(value, dict) or value.get("status") != "verified"
            for value in destinations.values()
        ):
            return False
        if expected:
            verified_grades = {
                str(name).split(":", 1)[0].upper()
                for name, value in (destinations or {}).items()
                if isinstance(value, dict) and value.get("status") == "verified"
            }
            return all(str(grade).upper() in verified_grades for grade in expected)
        if isinstance(destinations, dict) and destinations:
            return all(
                isinstance(value, dict) and value.get("status") == "verified"
                for value in destinations.values()
            )
        if entry.get("status") == "uploaded":
            return True
        return entry.get("status") == "skipped" and config.REMEMBER_SKIPPED

    def mark(self, key: str, status: str, **info) -> None:
        previous = self._data.get(key, {})
        # Keep destination lifecycle records when legacy callers update top-level state.
        destinations = previous.get("_destinations", {}) if isinstance(previous, dict) else {}
        self._data[key] = {
            **(previous if isinstance(previous, dict) else {}),
            "status": status, "at": self._now(), **info,
        }
        if destinations:
            self._data[key]["_destinations"] = destinations
        self._save()

    def set_expected_grades(self, key: str, grades: list[str]) -> None:
        """Persist all Grade destinations intended for this operation before it starts."""
        entry = self._data.setdefault(key, {})
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid state entry for recording {key!r}")
        existing = entry.get("_expected_grades", [])
        if not isinstance(existing, list):
            raise ValueError(f"Invalid expected Grade list for recording {key!r}")
        if not isinstance(grades, list) or not grades:
            raise ValueError("At least one expected Grade is required.")
        entry["_expected_grades"] = sorted({str(value).upper() for value in existing + grades if value})
        entry["at"] = self._now()
        self._save()

    def mark_destination(self, key: str, destination_key: str, status: str, **info) -> None:
        """Update one Grade/Part independently without overwriting sibling destinations."""
        entry = self._data.setdefault(key, {})
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid state entry for recording {key!r}")
        destinations = entry.setdefault("_destinations", {})
        destinations[destination_key] = {
            **destinations.get(destination_key, {}),
            "status": status, "at": self._now(), **info,
        }
        states = [value.get("status") for value in destinations.values() if isinstance(value, dict)]
        expected = entry.get("_expected_grades", [])
        verified_grades = {
            str(name).split(":", 1)[0].upper()
            for name, value in destinations.items()
            if isinstance(value, dict) and value.get("status") == "verified"
        }
        all_destinations_verified = bool(states) and all(value == "verified" for value in states)
        if expected:
            complete = (
                all_destinations_verified
                and all(str(grade).upper() in verified_grades for grade in expected)
            )
        else:
            complete = all_destinations_verified
        if complete:
            entry["status"] = "uploaded"
        elif any(value == "verified" for value in states):
            entry["status"] = "partial"
        elif status == "failed":
            entry["status"] = "failed"
        else:
            entry["status"] = status
        entry["at"] = self._now()
        self._save()

    def forget_destination(self, key: str, destination_key: str) -> None:
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return
        destinations = entry.get("_destinations")
        if isinstance(destinations, dict):
            destinations.pop(destination_key, None)
            if not destinations:
                entry.pop("_destinations", None)
                entry.pop("status", None)
                entry.pop("at", None)
                if not entry:
                    self._data.pop(key, None)
            else:
                states = [value.get("status") for value in destinations.values() if isinstance(value, dict)]
                expected = entry.get("_expected_grades", [])
                verified_grades = {
                    str(name).split(":", 1)[0].upper()
                    for name, value in destinations.items()
                    if isinstance(value, dict) and value.get("status") == "verified"
                }
                all_destinations_verified = bool(states) and all(value == "verified" for value in states)
                complete = (
                    all_destinations_verified
                    and all(str(grade).upper() in verified_grades for grade in expected)
                    if expected else all_destinations_verified
                )
                entry["status"] = "uploaded" if complete else (
                    "partial" if any(value == "verified" for value in states) else "failed"
                )
                entry["at"] = self._now()
            self._save()

    def forget(self, key: str) -> None:
        """Forget legacy status without deleting newer per-destination state."""
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return
        destinations = entry.get("_destinations")
        if isinstance(destinations, dict) and destinations:
            # A legacy Undo item does not identify a specific Part; preserve
            # all newer destinations and only recalculate the summary.
            states = [value.get("status") for value in destinations.values() if isinstance(value, dict)]
            expected = entry.get("_expected_grades", [])
            verified_grades = {
                str(name).split(":", 1)[0].upper()
                for name, value in destinations.items()
                if isinstance(value, dict) and value.get("status") == "verified"
            }
            all_verified = bool(states) and all(value == "verified" for value in states)
            complete = all_verified and all(str(grade).upper() in verified_grades for grade in expected)
            entry["status"] = "uploaded" if complete else (
                "partial" if any(value == "verified" for value in states) else "failed"
            )
            entry["at"] = self._now()
            self._save()
            return
        self._data.pop(key, None)
        self._save()
