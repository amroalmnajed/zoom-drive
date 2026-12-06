"""Grade/Part/session routing using operator-verified Google Drive configuration."""
from __future__ import annotations

from typing import Any
import logging
import re

import config


class RoutingConfigurationError(ValueError):
    """Raised when a requested Grade/Part destination is not explicitly configured."""


SESSIONS_PER_PART = {"G9": 4, "G10": 10}
log = logging.getLogger("zoom_to_drive")


def part_for_session(grade: str, session_number: int) -> tuple[int, int]:
    grade = str(grade).upper().strip()
    if grade not in SESSIONS_PER_PART:
        raise RoutingConfigurationError(f"Unsupported Grade {grade!r}; expected G9 or G10.")
    if isinstance(session_number, bool) or not isinstance(session_number, int) or not 1 <= session_number <= 999:
        raise RoutingConfigurationError("Session number must be an integer from 1 through 999.")
    per_part = SESSIONS_PER_PART[grade]
    part_number = (session_number - 1) // per_part + 1
    within_part = (session_number - 1) % per_part + 1
    return part_number, within_part


def _part_map(grade: str) -> dict[str, dict[str, Any]]:
    routing = getattr(config, "PART_ROUTING", {})
    value = routing.get(str(grade).upper(), {}) if isinstance(routing, dict) else {}
    if not isinstance(value, dict):
        raise RoutingConfigurationError(f"PART_ROUTING_JSON entry for {grade} must be an object.")
    return value


def configured_part_folder_ids(grade: str) -> list[str]:
    """Return all explicitly configured Part folder IDs for cumulative session discovery."""
    mapping = _part_map(grade)
    ids: list[str] = []
    seen: set[str] = set()
    for part_key, entry in sorted(mapping.items(), key=lambda item: int(item[0]) if str(item[0]).isdigit() else 10**9):
        if not isinstance(entry, dict):
            raise RoutingConfigurationError(f"{grade} Part {part_key} routing must be an object.")
        folder_id = str(entry.get("folder_id", "")).strip()
        if not folder_id or folder_id.startswith("YOUR_"):
            continue
        if folder_id in seen:
            raise RoutingConfigurationError(
                f"Duplicate Drive folder ID configured for multiple {grade} Parts; verify PART_ROUTING_JSON."
            )
        seen.add(folder_id)
        ids.append(folder_id)
    if not ids:
        raise RoutingConfigurationError(
            f"No Part folders are configured for {grade}. Set PART_ROUTING_JSON with manually verified folder_id "
            "and index_file_id values for each Part."
        )
    return ids


def resolve_destination(grade: str, session_number: int) -> dict[str, Any]:
    """Resolve cumulative Session -> Part and require both folder and index IDs."""
    grade = str(grade).upper().strip()
    part_number, within_part = part_for_session(grade, session_number)
    entry = _part_map(grade).get(str(part_number))
    if not isinstance(entry, dict):
        raise RoutingConfigurationError(
            f"{grade} Part {part_number} is not configured for Session S{session_number}. "
            "Add its manually verified folder_id and index_file_id to PART_ROUTING_JSON. "
            "The bot will not fall back to a Grade root folder."
        )
    folder_id = str(entry.get("folder_id", "")).strip()
    index_file_id = str(entry.get("index_file_id", "")).strip()
    if not folder_id or folder_id.startswith("YOUR_"):
        raise RoutingConfigurationError(f"{grade} Part {part_number} is missing a verified folder_id.")
    if not index_file_id or index_file_id.startswith("YOUR_"):
        raise RoutingConfigurationError(f"{grade} Part {part_number} is missing a verified index_file_id.")
    return {
        "grade": grade,
        "session_number": session_number,
        "part_number": part_number,
        "within_part_session": within_part,
        "folder_id": folder_id,
        "index_file_id": index_file_id,
        "destination_key": f"{grade}:P{part_number}",
        "folder_name": str(entry.get("name") or f"{grade} Part {part_number}"),
    }


def destination_folder(grade_folder: dict, destination: dict[str, Any]) -> dict[str, Any]:
    """Combine Grade-level OAuth settings with a verified Part destination."""
    folder = dict(grade_folder)
    folder.update({
        "id": destination["folder_id"],
        "index_file_id": destination["index_file_id"],
        "part_number": destination["part_number"],
        "destination_key": destination["destination_key"],
        "name": f"{grade_folder.get('name', destination['grade'])} — Part {destination['part_number']}",
    })
    return folder

def retry_session_for_grade(state_store, recording_key: str, grade: str) -> int | None:
    """Return the one incomplete stored Session for a Grade, never a newly allocated one."""
    grade = str(grade).upper().strip()
    record = state_store.get(recording_key) or {}
    if isinstance(record, dict) and record.get("status") == "manual_reconciliation":
        raise RoutingConfigurationError(
            f"Recording {recording_key!r} requires manual reconciliation before selecting or allocating a session."
        )
    destinations = record.get("_destinations", {})
    if not isinstance(destinations, dict):
        raise RoutingConfigurationError(
            f"Invalid destination state for recording {recording_key!r}; refusing a new session number."
        )
    pending = []
    resumable_statuses = {
        "uploading",
        "video_uploaded",
        "index_pending",
        "index_updated",
        "failed",
        "needs_revalidation",
    }
    for destination_key, entry in destinations.items():
        if not str(destination_key).upper().startswith(f"{grade}:"):
            continue
        if not isinstance(entry, dict) or entry.get("status") not in resumable_statuses:
            continue
        session_number = entry.get("session_number")
        if isinstance(session_number, int) and not isinstance(session_number, bool) and session_number > 0:
            expected_part, _within = part_for_session(grade, session_number)
            expected_key = f"{grade}:P{expected_part}"
            if str(destination_key).upper() != expected_key:
                raise RoutingConfigurationError(
                    f"Stored retry session {session_number} does not match destination {destination_key}; refusing to reroute it."
                )
            pending.append(session_number)
    if len(pending) > 1:
        raise RoutingConfigurationError(
            f"Multiple incomplete {grade} destinations exist for recording {recording_key!r} "
            f"(sessions {sorted(pending)}); refusing to choose one automatically."
        )
    return pending[0] if pending else None


def next_session_for_grade(drive, grade: str) -> int:
    """Find the next cumulative session across all configured Part folders.

    Every configured folder is explicitly named; Drive listing errors are fatal.
    A single session number found in multiple Parts is treated as an ambiguous
    destination rather than choosing one arbitrarily.
    """
    if drive is None:
        raise RoutingConfigurationError("A Google Drive connection is required to determine the next Session.")
    folder_ids = configured_part_folder_ids(grade)
    seen_sessions: dict[int, tuple[str, str]] = {}
    for folder_id in folder_ids:
        page_token = None
        while True:
            try:
                request = drive.files().list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields="nextPageToken,files(id,name)",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                result = request.execute(num_retries=3)
            except Exception as exc:
                raise RoutingConfigurationError(
                    f"Could not list configured {grade} Part folder {folder_id}; "
                    "refusing to guess Session S1 or any other number."
                ) from exc
            for item in result.get("files", []):
                match = re.search(r"_(G9|G10)_S(\d+)\.mp4$", item.get("name", ""), re.IGNORECASE)
                if not match:
                    continue
                filename_grade = match.group(1).upper()
                if filename_grade != grade:
                    raise RoutingConfigurationError(
                        f"{filename_grade} recording {item.get('name')} is present in a {grade} Part folder."
                    )
                session = int(match.group(2))
                expected_part, _within_part = part_for_session(grade, session)
                expected_entry = _part_map(grade).get(str(expected_part))
                expected_folder = (
                    str(expected_entry.get("folder_id", "")).strip()
                    if isinstance(expected_entry, dict) else ""
                )
                if expected_folder != folder_id:
                    raise RoutingConfigurationError(
                        f"{grade} S{session} is stored in Part folder {folder_id}, "
                        f"but cumulative numbering assigns it to Part {expected_part} ({expected_folder or 'unconfigured'})."
                    )
                file_id = str(item.get("id") or item.get("name") or "")
                if session in seen_sessions and seen_sessions[session] != (folder_id, file_id):
                    raise RoutingConfigurationError(
                        f"Duplicate destination detected for {grade} S{session} in multiple Drive files."
                    )
                seen_sessions[session] = (folder_id, file_id)
            page_token = result.get("nextPageToken")
            if not page_token:
                break

    if seen_sessions:
        numbers = sorted(seen_sessions)
        gaps = [number for number in range(1, numbers[-1] + 1) if number not in seen_sessions]
        if gaps:
            log.warning("Suspicious missing %s sessions in configured Drive Parts: %s", grade, gaps[:30])
    return max(seen_sessions, default=0) + 1
