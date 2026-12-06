"""undo_store.py - remembers what each run did so it can be reverted."""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from utils import atomic_write_json, get_state_io_lock

log = logging.getLogger("zoom_to_drive")

MAX_ENTRIES = 50


class UndoStore:
    """Manages undo history for uploads and docx changes."""

    def __init__(self, path: Path) -> None:
        """Initialize undo store from file.

        Args:
            path: Path to the undo history JSON file
        """
        self.path = path
        self._data: list[dict] = []
        with get_state_io_lock(path.parent):
            if path.exists():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(loaded, list) or any(not isinstance(item, dict) for item in loaded):
                        raise ValueError("undo history must be a list of objects")
                    self._data = loaded
                except (json.JSONDecodeError, OSError, ValueError) as exc:
                    log.error("Could not safely read %s (%s); refusing to overwrite Undo history.", path, exc)
                    raise

    def _save(self) -> None:
        """Atomically persist Undo history without replacing unreadable history."""
        with get_state_io_lock(self.path.parent):
            self._data = self._data[-MAX_ENTRIES:]
            atomic_write_json(self.path, self._data)

    def add(self, entry: dict) -> str:
        """Add an Undo entry, idempotently reusing an active lifecycle key."""
        idempotency_key = entry.get("idempotency_key")
        if idempotency_key:
            existing = next(
                (item for item in self._data
                 if item.get("idempotency_key") == idempotency_key and not item.get("undone")),
                None,
            )
            if existing:
                entry_id = existing["id"]
                created_at = existing.get("at", datetime.now(timezone.utc).isoformat())
                existing.update(entry)
                existing["id"] = entry_id
                existing["at"] = created_at
                existing["undone"] = False
                self._save()
                return entry_id

        entry = {
            "id": uuid.uuid4().hex[:10],
            "at": datetime.now(timezone.utc).isoformat(),
            "undone": False,
            **entry,
        }
        self._data.append(entry)
        self._save()
        return entry["id"]

    def get(self, entry_id: str) -> Optional[dict]:
        """Retrieve an entry by ID.

        Args:
            entry_id: Entry ID to retrieve

        Returns:
            Entry dictionary or None if not found
        """
        return next((e for e in self._data if e["id"] == entry_id), None)

    def recent(self, n: int = 5) -> list[dict]:
        """Get recent undoable entries.

        Args:
            n: Maximum number of entries to return

        Returns:
            List of entries (newest first) that haven't been undone
        """
        return [e for e in reversed(self._data) if not e.get("undone")][:n]

    def mark_drive_action_pending(
        self,
        entry_id: str,
        action_status: str,
        *,
        receipt: Optional[dict] = None,
        issued_at: Optional[str] = None,
    ) -> None:
        """Persist pre-request Drive action intent and optional signed receipt before mutating Drive."""
        e = self.get(entry_id)
        if e:
            e["drive_action_status"] = action_status
            e["drive_action_at"] = issued_at or datetime.now(timezone.utc).isoformat()
            if receipt is not None:
                e["drive_action_receipt"] = receipt
            else:
                e.pop("drive_action_receipt", None)
            self._save()

    def mark_drive_action_completed(
        self,
        entry_id: str,
        action_status: str,
        *,
        receipt: Optional[dict] = None,
        issued_at: Optional[str] = None,
    ) -> None:
        """Persist confirmed Drive action result and signed receipt even if later writes fail."""
        e = self.get(entry_id)
        if e:
            e["drive_action_status"] = action_status
            e["drive_action_at"] = issued_at or datetime.now(timezone.utc).isoformat()
            if receipt is not None:
                e["drive_action_receipt"] = receipt
            else:
                e.pop("drive_action_receipt", None)
            self._save()

    def clear_drive_action_pending(self, entry_id: str) -> None:
        """Clear a pending Drive action status and receipt when aborted before mutating Drive."""
        e = self.get(entry_id)
        if e and str(e.get("drive_action_status", "")).startswith("pending_"):
            e.pop("drive_action_status", None)
            e.pop("drive_action_at", None)
            e.pop("drive_action_receipt", None)
            self._save()

    def mark_index_action_pending(
        self,
        entry_id: str,
        action_status: str,
        *,
        receipt: Optional[dict] = None,
        issued_at: Optional[str] = None,
    ) -> None:
        """Persist pre-request index Undo intent and signed receipt before mutating Docs/DOCX."""
        e = self.get(entry_id)
        if e:
            e["index_action_status"] = action_status
            e["index_action_at"] = issued_at or datetime.now(timezone.utc).isoformat()
            if receipt is not None:
                e["index_action_receipt"] = receipt
            else:
                e.pop("index_action_receipt", None)
            self._save()

    def mark_index_action_completed(
        self,
        entry_id: str,
        action_status: str,
        *,
        receipt: Optional[dict] = None,
        issued_at: Optional[str] = None,
    ) -> None:
        """Persist confirmed index Undo completion and signed receipt for idempotent retry."""
        e = self.get(entry_id)
        if e:
            e["index_action_status"] = action_status
            e["index_action_at"] = issued_at or datetime.now(timezone.utc).isoformat()
            if receipt is not None:
                e["index_action_receipt"] = receipt
            else:
                e.pop("index_action_receipt", None)
            self._save()

    def clear_index_action_pending(self, entry_id: str) -> None:
        """Clear pending index Undo status when safely aborted prior to modifying the document."""
        e = self.get(entry_id)
        if e and str(e.get("index_action_status", "")).startswith("pending_"):
            e.pop("index_action_status", None)
            e.pop("index_action_at", None)
            e.pop("index_action_receipt", None)
            self._save()

    def mark_undone(self, entry_id: str) -> None:
        """Mark an entry as undone.

        Args:
            entry_id: Entry ID to mark as undone
        """
        e = self.get(entry_id)
        if e:
            e["undone"] = True
            self._save()
