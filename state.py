from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import config
from utils import atomic_write_json, get_state_io_lock

log = logging.getLogger("zoom_to_drive")


class StateStore:
    """Atomic recording state store with backward-compatible destination records."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._data: dict[str, dict] = {}
        with get_state_io_lock(path.parent):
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
        atomic_write_json(self.path, self._data)

    def get(self, key: str) -> dict | None:
        entry = self._data.get(key)
        return dict(entry) if isinstance(entry, dict) else None

    def get_destination(self, key: str, destination_key: str) -> dict | None:
        entry = self._data.get(key, {})
        destinations = entry.get("_destinations", {}) if isinstance(entry, dict) else {}
        dest = destinations.get(destination_key) if isinstance(destinations, dict) else None
        return dict(dest) if isinstance(dest, dict) else None

    def requires_manual_reconciliation(self, key: str) -> bool:
        """Return True when restored legacy state lacks verifiable destination/session metadata."""
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return False
        if entry.get("status") == "manual_reconciliation":
            return True
        destinations = entry.get("_destinations")
        return isinstance(destinations, dict) and any(
            isinstance(value, dict) and value.get("status") == "manual_reconciliation"
            for value in destinations.values()
        )

    def should_hide(self, key: str) -> bool:
        """Hide verified entries, while never hiding unauthenticated/revalidation-pending entries."""
        entry = self._data.get(key)
        if not isinstance(entry, dict):
            return False
        if entry.get("status") in ("needs_revalidation", "manual_reconciliation"):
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

    @staticmethod
    def _summarize_destinations(entry: dict, *, fallback_status: str = "failed") -> str:
        """Compute top-level summary status from per-destination statuses."""
        destinations = entry.get("_destinations") or {}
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
        if complete:
            return "uploaded"
        if any(value == "verified" for value in states):
            return "partial"
        if any(value == "manual_reconciliation" for value in states):
            return "manual_reconciliation"
        if any(value == "needs_revalidation" for value in states):
            return "needs_revalidation"
        return fallback_status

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
        fallback = "failed" if status == "failed" else status
        entry["status"] = self._summarize_destinations(entry, fallback_status=fallback)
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
                entry["status"] = self._summarize_destinations(entry, fallback_status="failed")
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
            entry["status"] = self._summarize_destinations(entry, fallback_status="failed")
            entry["at"] = self._now()
            self._save()
            return
        self._data.pop(key, None)
        self._save()
