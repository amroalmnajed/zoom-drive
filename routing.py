"""Grade/Part/session routing using operator-verified Google Drive configuration."""
from __future__ import annotations

from typing import Any

import config


class RoutingConfigurationError(ValueError):
    """Raised when a requested Grade/Part destination is not explicitly configured."""


SESSIONS_PER_PART = {"G9": 4, "G10": 10}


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
            f"{grade} S{session_number} belongs to Part {part_number}, but that Part is not configured. "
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
