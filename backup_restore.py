"""Validated, crash-safe transactional backup and restore for Zoom-to-Drive state."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import uuid
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator, Optional

from state import StateStore
from routing import RoutingConfigurationError, resolve_destination
from undo_ownership import (
    BACKUP_FORMAT_VERSION,
    VALID_DRIVE_ACTION_STATUSES,
    VALID_INDEX_ACTION_STATUSES,
    VALID_INDEX_KINDS,
    create_backup_manifest,
    verify_backup_manifest,
    verify_entry_docx_completion_receipt,
    verify_entry_docx_undo_proof,
    verify_entry_drive_action_receipt,
    verify_entry_gdoc_completion_receipt,
    verify_entry_gdoc_undo_proof,
    verify_entry_index_action_receipt,
)
from undo_store import UndoStore
from utils import get_state_io_lock

log = logging.getLogger("zoom_to_drive")

SUPPORTED_BACKUP_FORMAT_VERSION = 1

EXPECTED_STATE_FILENAME = "processed.json"
EXPECTED_UNDO_FILENAME = "undo_history.json"
EXPECTED_MANIFEST_FILENAME = "backup_manifest.json"
EXPECTED_ARCHIVE_FILES = frozenset({EXPECTED_STATE_FILENAME, EXPECTED_UNDO_FILENAME})
ALLOWED_ARCHIVE_FILES = EXPECTED_ARCHIVE_FILES | {EXPECTED_MANIFEST_FILENAME}

# Measured production state sizes are typically kilobytes to a few megabytes
# (UndoStore caps at 50 entries; processed.json grows linearly with sessions).
# Limits give ample headroom while stopping zip bombs and oversized uploads.
MAX_BACKUP_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_BACKUP_ENTRY_BYTES = 16 * 1024 * 1024
MAX_BACKUP_TOTAL_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024

_JOURNAL_FILENAME = ".restore_tx_journal.json"
_TX_ROOT_DIRNAME = ".restore_tx"

_VERSION_MARKER_KEYS = frozenset({
    "version",
    "schema_version",
    "backup_version",
    "format_version",
})

_VALID_STATE_STATUSES = frozenset({
    "uploaded",
    "skipped",
    "failed",
    "partial",
    "uploading",
    "video_uploaded",
    "index_pending",
    "index_updated",
    "verified",
    "needs_revalidation",
    "manual_reconciliation",
})

_VALID_DESTINATION_STATUSES = frozenset({
    "uploading",
    "video_uploaded",
    "index_pending",
    "index_updated",
    "verified",
    "failed",
    "needs_revalidation",
    "manual_reconciliation",
})

_LEGACY_UPLOAD_CLAIM_STATUSES = frozenset({
    "uploaded",
    "partial",
    "uploading",
    "video_uploaded",
    "index_pending",
    "index_updated",
    "verified",
})

_DOWNGRADED_UNSIGNED_STATUSES = frozenset({
    "uploaded",
    "skipped",
    "partial",
    "uploading",
    "video_uploaded",
    "index_pending",
    "index_updated",
    "verified",
})
_RESTORED_REVALIDATION_STATUSES = _DOWNGRADED_UNSIGNED_STATUSES

@contextmanager
def _acquire_state_locks(state_path: Path, undo_path: Path) -> Iterator[None]:
    """Acquire shared state I/O locks in deterministic path order across directories."""
    dirs = sorted({state_path.parent.resolve(), undo_path.parent.resolve()}, key=str)
    first_lock = get_state_io_lock(dirs[0])
    if len(dirs) == 1:
        with first_lock:
            yield
        return
    second_lock = get_state_io_lock(dirs[1])
    with first_lock:
        with second_lock:
            yield


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON object key {key!r} is not allowed")
        obj[key] = value
    return obj


class RestoreOutcome(str, Enum):
    """Distinct outcomes for backup restore and startup transaction recovery."""

    SUCCESS = "success"
    INVALID_ARCHIVE = "invalid_archive"
    INVALID_STATE_STRUCTURE = "invalid_state_structure"
    UNSUPPORTED_BACKUP_VERSION = "unsupported_backup_version"
    ROLLED_BACK = "rolled_back"
    RECOVERY_REQUIRED = "recovery_required"


@dataclass(frozen=True)
class RestoreResult:
    """Structured result describing validation, transaction, or recovery outcome."""

    outcome: RestoreOutcome
    ok: bool
    message: str
    detail: str = ""
    restored_files: tuple[str, ...] = ()
    recovered_action: Optional[str] = None


def _journal_path_for(state_path: Path) -> Path:
    return state_path.parent / _JOURNAL_FILENAME


def _tx_root_for(state_path: Path) -> Path:
    return state_path.parent / _TX_ROOT_DIRNAME


def _fsync_dir(dir_path: Path) -> None:
    """Best-effort directory fsync for POSIX durability (no-op where unsupported, e.g. Windows)."""
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _durable_write_bytes(target_path: Path, data: bytes, temp_name: Optional[str] = None) -> None:
    """Write bytes to an adjacent temp file, fsync, and atomically replace target_path."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / (temp_name or f".{target_path.name}.tmp.{uuid.uuid4().hex}")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic_replace_file(tmp_path, target_path)
        _fsync_dir(target_path.parent)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_replace_file(src_path: Path, dst_path: Path) -> None:
    """Atomically replace dst_path with src_path on the same filesystem."""
    os.replace(src_path, dst_path)


def _durable_copy_replace(src_path: Path, dst_path: Path, tx_id: str) -> None:
    """Stage src_path into dst_path's directory and atomically replace dst_path."""
    data = src_path.read_bytes()
    _durable_write_bytes(
        dst_path,
        data,
        temp_name=f".{dst_path.name}.restore_tmp.{tx_id}.{uuid.uuid4().hex[:8]}",
    )


def _durable_write_json(target_path: Path, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    _durable_write_bytes(target_path, encoded)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Non-standard JSON constant {value!r} is not allowed")


def _is_non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_iso_timestamp(value: object) -> bool:
    if not _is_non_empty_str(value):
        return False
    try:
        datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _is_supported_record_version(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value == SUPPORTED_BACKUP_FORMAT_VERSION
    if isinstance(value, str):
        return value.strip() == str(SUPPORTED_BACKUP_FORMAT_VERSION)
    return False


def _check_record_version(record: dict[str, Any], label: str) -> Optional[str]:
    for key in _VERSION_MARKER_KEYS:
        if key in record and not _is_supported_record_version(record[key]):
            return f"Unsupported {key} {record[key]!r} in {label} (supported: {SUPPORTED_BACKUP_FORMAT_VERSION})."
    return None


def validate_processed_state_data(data: object) -> tuple[bool, Optional[RestoreOutcome], str]:
    """Validate parsed processed.json against StateStore schema and supported version."""
    if not isinstance(data, dict):
        return False, RestoreOutcome.INVALID_STATE_STRUCTURE, "processed.json must be a JSON object."

    for key, entry in data.items():
        if not _is_non_empty_str(key):
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, "processed.json contains an empty or non-string recording key."
        if key in _VERSION_MARKER_KEYS and not isinstance(entry, dict):
            return (
                False,
                RestoreOutcome.UNSUPPORTED_BACKUP_VERSION,
                f"Unsupported wrapped state format using top-level key {key!r}={entry!r}.",
            )
        if not isinstance(entry, dict):
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"processed.json entry {key!r} must be a JSON object."

        ver_err = _check_record_version(entry, f"processed.json[{key!r}]")
        if ver_err:
            return False, RestoreOutcome.UNSUPPORTED_BACKUP_VERSION, ver_err

        has_status = "status" in entry
        has_destinations = "_destinations" in entry
        has_expected = "_expected_grades" in entry
        if not (has_status or has_destinations or has_expected):
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"processed.json entry {key!r} is missing required state fields.",
            )

        if has_status:
            status = entry["status"]
            if not isinstance(status, str) or status not in _VALID_STATE_STATUSES:
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"processed.json entry {key!r} has invalid status {status!r}.",
                )

        if "at" in entry and entry["at"] is not None and not _is_valid_iso_timestamp(entry["at"]):
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"processed.json entry {key!r} has invalid 'at' timestamp."

        if has_expected:
            expected = entry["_expected_grades"]
            if not isinstance(expected, list) or any(not _is_non_empty_str(g) for g in expected):
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"processed.json entry {key!r} has invalid '_expected_grades'.",
                )

        if has_destinations:
            destinations = entry["_destinations"]
            if not isinstance(destinations, dict):
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"processed.json entry {key!r} field '_destinations' must be a JSON object.",
                )
            for dest_key, dest in destinations.items():
                if not _is_non_empty_str(dest_key) or not isinstance(dest, dict):
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"processed.json entry {key!r} has malformed destination {dest_key!r}.",
                    )
                d_status = dest.get("status")
                if not isinstance(d_status, str) or d_status not in _VALID_DESTINATION_STATUSES:
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"processed.json destination {key!r}.{dest_key!r} has invalid status {d_status!r}.",
                    )
                if "at" in dest and dest["at"] is not None and not _is_valid_iso_timestamp(dest["at"]):
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"processed.json destination {key!r}.{dest_key!r} has invalid 'at' timestamp.",
                    )
                for int_field in ("session_number", "part_number"):
                    if int_field in dest and dest[int_field] is not None:
                        if not _is_int(dest[int_field]) or dest[int_field] < 1:
                            return (
                                False,
                                RestoreOutcome.INVALID_STATE_STRUCTURE,
                                f"processed.json destination {key!r}.{dest_key!r} has invalid {int_field}.",
                            )
                if "video_owned" in dest and dest["video_owned"] is not None and not isinstance(dest["video_owned"], bool):
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"processed.json destination {key!r}.{dest_key!r} field 'video_owned' must be boolean.",
                    )
                for str_field in (
                    "topic", "grade", "destination_folder_id", "index_file_id",
                    "drive_file_id", "web_view_link", "index_result",
                    "index_file_id_verified", "index_kind", "docx_id", "docx_name",
                    "docx_row_label", "docx_row_mode", "docx_row_date",
                    "gdoc_pre_revision_id", "gdoc_post_revision_id",
                    "error", "operation_id",
                ):
                    if str_field in dest and dest[str_field] is not None and not isinstance(dest[str_field], str):
                        return (
                            False,
                            RestoreOutcome.INVALID_STATE_STRUCTURE,
                            f"processed.json destination {key!r}.{dest_key!r} field {str_field!r} must be a string.",
                        )
                if dest.get("index_kind") is not None and dest.get("index_kind") not in VALID_INDEX_KINDS:
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"processed.json destination {key!r}.{dest_key!r} field 'index_kind' is unsupported.",
                    )
                for proof_field in (
                    "ownership_proof", "docx_undo_proof", "docx_completion_receipt",
                    "gdoc_undo_proof", "gdoc_completion_receipt",
                ):
                    if proof_field in dest and dest[proof_field] is not None and not isinstance(dest[proof_field], dict):
                        return (
                            False,
                            RestoreOutcome.INVALID_STATE_STRUCTURE,
                            f"processed.json destination {key!r}.{dest_key!r} field {proof_field!r} must be a JSON object.",
                        )
                for xml_field in ("original_cell_xml", "post_cell_xml", "original_cell_snapshot", "post_cell_snapshot"):
                    if xml_field in dest and dest[xml_field] is not None:
                        xml_list = dest[xml_field]
                        if not isinstance(xml_list, list) or any(not isinstance(item, str) for item in xml_list):
                            return (
                                False,
                                RestoreOutcome.INVALID_STATE_STRUCTURE,
                                f"processed.json destination {key!r}.{dest_key!r} field {xml_field!r} must be a list of strings.",
                            )

        for int_field in ("session_number", "session", "part_number"):
            if int_field in entry and entry[int_field] is not None:
                if not _is_int(entry[int_field]) or entry[int_field] < 1:
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"processed.json entry {key!r} has invalid {int_field}.",
                    )

        if "video_owned" in entry and entry["video_owned"] is not None and not isinstance(entry["video_owned"], bool):
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"processed.json entry {key!r} field 'video_owned' must be boolean.",
            )

        if "ownership_proof" in entry and entry["ownership_proof"] is not None and not isinstance(entry["ownership_proof"], dict):
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"processed.json entry {key!r} field 'ownership_proof' must be a JSON object.",
            )

        for str_field in (
            "topic", "folder", "error", "grade", "folder_key",
            "destination_folder_id", "index_file_id", "drive_file_id",
            "web_view_link", "operation_id",
            "_manual_reconciliation_reason", "_legacy_prior_status",
        ):
            if str_field in entry and entry[str_field] is not None and not isinstance(entry[str_field], str):
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"processed.json entry {key!r} field {str_field!r} must be a string.",
                )

    return True, None, "OK"


def validate_undo_history_data(data: object) -> tuple[bool, Optional[RestoreOutcome], str]:
    """Validate parsed undo_history.json against UndoStore schema and supported version."""
    if isinstance(data, dict):
        for key in _VERSION_MARKER_KEYS:
            if key in data:
                return (
                    False,
                    RestoreOutcome.UNSUPPORTED_BACKUP_VERSION,
                    f"Unsupported wrapped undo_history format using key {key!r}={data[key]!r}.",
                )
        return False, RestoreOutcome.INVALID_STATE_STRUCTURE, "undo_history.json must be a JSON array of objects."
    if not isinstance(data, list):
        return False, RestoreOutcome.INVALID_STATE_STRUCTURE, "undo_history.json must be a JSON array of objects."

    seen_ids: set[str] = set()
    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"undo_history.json[{idx}] must be a JSON object."

        ver_err = _check_record_version(entry, f"undo_history.json[{idx}]")
        if ver_err:
            return False, RestoreOutcome.UNSUPPORTED_BACKUP_VERSION, ver_err

        entry_id = entry.get("id")
        if not _is_non_empty_str(entry_id):
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"undo_history.json[{idx}] is missing a non-empty string 'id'."
        if entry_id in seen_ids:
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"undo_history.json contains duplicate entry id {entry_id!r}."
        seen_ids.add(entry_id)

        if not any(k in entry for k in ("at", "undone", "rec_key", "video_id", "docx_id", "idempotency_key")):
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"undo_history.json[{idx}] is missing required undo metadata fields.",
            )

        if "at" in entry and entry["at"] is not None and not _is_valid_iso_timestamp(entry["at"]):
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"undo_history.json[{idx}] has invalid 'at' timestamp."

        for bool_field in ("undone", "video_uploaded", "video_owned", "docx_updated"):
            if bool_field in entry and entry[bool_field] is not None and not isinstance(entry[bool_field], bool):
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"undo_history.json[{idx}] field {bool_field!r} must be boolean.",
                )

        for int_field in ("session", "part_number"):
            if int_field in entry and entry[int_field] is not None:
                if not _is_int(entry[int_field]) or entry[int_field] < 1:
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"undo_history.json[{idx}] field {int_field!r} must be a positive integer.",
                    )

        for str_field in (
            "idempotency_key", "rec_key", "state_destination", "topic",
            "folder_key", "folder_name", "grade", "destination_folder_id",
            "video_name", "video_id", "ownership", "link", "index_kind",
            "docx_id", "docx_name", "docx_row_label", "docx_row_mode", "docx_row_date",
            "gdoc_pre_revision_id", "gdoc_post_revision_id",
            "operation_id", "drive_action_status", "drive_action_at",
            "index_action_status", "index_action_at",
        ):
            if str_field in entry and entry[str_field] is not None and not isinstance(entry[str_field], str):
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"undo_history.json[{idx}] field {str_field!r} must be a string.",
                )
        if entry.get("index_kind") is not None and entry.get("index_kind") not in VALID_INDEX_KINDS:
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"undo_history.json[{idx}] field 'index_kind' has unsupported value {entry.get('index_kind')!r}.",
            )
        idx_action_status = entry.get("index_action_status")
        if idx_action_status is not None and idx_action_status not in VALID_INDEX_ACTION_STATUSES:
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"undo_history.json[{idx}] field 'index_action_status' has unsupported value {idx_action_status!r}.",
            )
        action_status = entry.get("drive_action_status")
        if action_status is not None and action_status not in VALID_DRIVE_ACTION_STATUSES:
            return (
                False,
                RestoreOutcome.INVALID_STATE_STRUCTURE,
                f"undo_history.json[{idx}] field 'drive_action_status' has unsupported value {action_status!r}.",
            )
        for proof_field in (
            "ownership_proof", "docx_undo_proof", "docx_completion_receipt",
            "gdoc_undo_proof", "gdoc_completion_receipt", "drive_action_receipt", "index_action_receipt",
        ):
            if proof_field in entry and entry[proof_field] is not None and not isinstance(entry[proof_field], dict):
                return (
                    False,
                    RestoreOutcome.INVALID_STATE_STRUCTURE,
                    f"undo_history.json[{idx}] field {proof_field!r} must be a JSON object.",
                )

        for xml_field in ("original_cell_xml", "post_cell_xml", "original_cell_snapshot", "post_cell_snapshot"):
            if xml_field in entry and entry[xml_field] is not None:
                xml_list = entry[xml_field]
                if not isinstance(xml_list, list) or any(not isinstance(item, str) for item in xml_list):
                    return (
                        False,
                        RestoreOutcome.INVALID_STATE_STRUCTURE,
                        f"undo_history.json[{idx}] field {xml_field!r} must be a list of strings.",
                    )

    return True, None, "OK"


def _validate_member_name(info: zipfile.ZipInfo) -> Optional[str]:
    """Return an error reason if ZipInfo entry path or flags are unsafe/unsupported."""
    name = info.filename
    if not name or "\x00" in name:
        return "Archive contains an empty or null-byte entry name."
    if info.flag_bits & 0x1:
        return f"Archive entry {name!r} is encrypted, which is unsupported."
    if info.is_dir() or name.endswith(("/", "\\")):
        return f"Archive contains unexpected directory entry {name!r}."
    if name.startswith(("/", "\\")) or (len(name) >= 2 and name[1] == ":"):
        return f"Archive contains absolute path entry {name!r}."
    if "\\" in name or "/" in name:
        posix_parts = PurePosixPath(name).parts
        win_parts = PureWindowsPath(name).parts
        if ".." in posix_parts or ".." in win_parts:
            return f"Archive contains path traversal entry {name!r}."
        return f"Archive contains nested or disallowed path {name!r}."
    if ".." in PurePosixPath(name).parts or ".." in PureWindowsPath(name).parts:
        return f"Archive contains path traversal entry {name!r}."
    if info.create_system == 3:
        unix_mode = (info.external_attr >> 16) & 0o170000
        if unix_mode != 0 and unix_mode != 0o100000:
            return f"Archive entry {name!r} has unsupported special file mode."
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return f"Archive entry {name!r} uses unsupported compression method ({info.compress_type})."
    if name not in ALLOWED_ARCHIVE_FILES:
        return f"Archive contains unexpected entry {name!r}."
    return None


def _extract_and_validate_archive(
    file_data: bytes,
    staging_dir: Path,
    *,
    max_archive_bytes: int,
    max_entry_bytes: int,
    max_total_bytes: int,
    allow_legacy_unsigned: bool = False,
) -> tuple[bool, Optional[RestoreOutcome], str]:
    """Validate archive structure, extract expected files to staging_dir, and validate JSON schemas."""
    if not isinstance(file_data, (bytes, bytearray)) or not file_data:
        return False, RestoreOutcome.INVALID_ARCHIVE, "Backup archive is empty."
    if len(file_data) > max_archive_bytes:
        return (
            False,
            RestoreOutcome.INVALID_ARCHIVE,
            f"Backup archive exceeds maximum compressed size ({len(file_data)} > {max_archive_bytes} bytes).",
        )

    try:
        zipf = zipfile.ZipFile(io.BytesIO(file_data), "r")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        return False, RestoreOutcome.INVALID_ARCHIVE, f"Corrupt or invalid ZIP archive: {exc}"

    staged_bytes: dict[str, bytes] = {}
    with zipf:
        infos = zipf.infolist()
        if not infos:
            return False, RestoreOutcome.INVALID_ARCHIVE, "ZIP archive contains no files."

        seen_names: set[str] = set()
        declared_total = 0
        for info in infos:
            err = _validate_member_name(info)
            if err:
                return False, RestoreOutcome.INVALID_ARCHIVE, err
            if info.filename in seen_names:
                return False, RestoreOutcome.INVALID_ARCHIVE, f"Archive contains duplicate entry {info.filename!r}."
            seen_names.add(info.filename)

            if info.file_size < 0 or info.file_size > max_entry_bytes:
                return (
                    False,
                    RestoreOutcome.INVALID_ARCHIVE,
                    f"Archive entry {info.filename!r} exceeds maximum entry size ({info.file_size} > {max_entry_bytes} bytes).",
                )
            declared_total += info.file_size
            if declared_total > max_total_bytes:
                return (
                    False,
                    RestoreOutcome.INVALID_ARCHIVE,
                    f"Archive declared uncompressed size exceeds limit ({declared_total} > {max_total_bytes} bytes).",
                )

        missing = sorted(EXPECTED_ARCHIVE_FILES - seen_names)
        if missing:
            return (
                False,
                RestoreOutcome.INVALID_ARCHIVE,
                f"Archive is missing required file(s): {', '.join(missing)}.",
            )

        total_actual = 0
        for info in infos:
            buf = bytearray()
            try:
                with zipf.open(info, "r") as member:
                    while True:
                        remaining_entry = max_entry_bytes - len(buf)
                        remaining_total = max_total_bytes - (total_actual + len(buf))
                        to_read = min(_READ_CHUNK_BYTES, remaining_entry + 1, remaining_total + 1)
                        chunk = member.read(max(1, to_read))
                        if not chunk:
                            break
                        if len(buf) + len(chunk) > max_entry_bytes:
                            return (
                                False,
                                RestoreOutcome.INVALID_ARCHIVE,
                                f"Decompressed entry {info.filename!r} exceeds maximum allowed size ({max_entry_bytes} bytes).",
                            )
                        if total_actual + len(buf) + len(chunk) > max_total_bytes:
                            return (
                                False,
                                RestoreOutcome.INVALID_ARCHIVE,
                                f"Total decompressed backup size exceeds limit ({max_total_bytes} bytes).",
                            )
                        buf.extend(chunk)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, OSError) as exc:
                return (
                    False,
                    RestoreOutcome.INVALID_ARCHIVE,
                    f"Corrupt ZIP entry or CRC failure in {info.filename!r}: {exc}",
                )

            raw_bytes = bytes(buf)
            total_actual += len(raw_bytes)
            if len(raw_bytes) != info.file_size:
                return (
                    False,
                    RestoreOutcome.INVALID_ARCHIVE,
                    f"Archive entry {info.filename!r} actual size ({len(raw_bytes)}) mismatches header ({info.file_size}).",
                )
            if (zlib.crc32(raw_bytes) & 0xFFFFFFFF) != info.CRC:
                return (
                    False,
                    RestoreOutcome.INVALID_ARCHIVE,
                    f"CRC mismatch for archive entry {info.filename!r}.",
                )
            staged_bytes[info.filename] = raw_bytes

    staging_dir.mkdir(parents=True, exist_ok=True)
    for expected_name in sorted(EXPECTED_ARCHIVE_FILES):
        _durable_write_bytes(staging_dir / expected_name, staged_bytes[expected_name])

    # Parse and schema-validate staged JSON files before starting any live-state mutation.
    parsed_files: dict[str, Any] = {}
    for expected_name in sorted(EXPECTED_ARCHIVE_FILES):
        staged_path = staging_dir / expected_name
        try:
            text = staged_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"{expected_name} is not valid UTF-8: {exc}"
        try:
            parsed_files[expected_name] = json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"{expected_name} contains invalid JSON: {exc}"

    ok, err_outcome, detail = validate_processed_state_data(parsed_files[EXPECTED_STATE_FILENAME])
    if not ok:
        return False, err_outcome, detail

    ok, err_outcome, detail = validate_undo_history_data(parsed_files[EXPECTED_UNDO_FILENAME])
    if not ok:
        return False, err_outcome, detail

    has_manifest = EXPECTED_MANIFEST_FILENAME in staged_bytes
    if has_manifest:
        try:
            manifest_text = staged_bytes[EXPECTED_MANIFEST_FILENAME].decode("utf-8")
            manifest_obj = json.loads(
                manifest_text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"Invalid backup manifest JSON: {exc}"
        if isinstance(manifest_obj, dict):
            fmt_ver = manifest_obj.get("backup_format_version")
            sch_ver = manifest_obj.get("schema_version")
            if (
                isinstance(fmt_ver, bool)
                or fmt_ver != BACKUP_FORMAT_VERSION
                or isinstance(sch_ver, bool)
                or sch_ver != BACKUP_FORMAT_VERSION
            ):
                return (
                    False,
                    RestoreOutcome.UNSUPPORTED_BACKUP_VERSION,
                    f"Unsupported backup manifest version: format={fmt_ver!r}, schema={sch_ver!r}.",
                )
        manifest_check = verify_backup_manifest(
            manifest_obj,
            expected_state_sha256=_sha256_bytes(staged_bytes[EXPECTED_STATE_FILENAME]),
            expected_undo_sha256=_sha256_bytes(staged_bytes[EXPECTED_UNDO_FILENAME]),
        )
        if not manifest_check.ok:
            return False, RestoreOutcome.INVALID_STATE_STRUCTURE, manifest_check.reason
    elif not allow_legacy_unsigned:
        return (
            False,
            RestoreOutcome.INVALID_ARCHIVE,
            "Backup archive is missing required signed backup_manifest.json; unauthenticated backups are rejected.",
        )

    # Every restored terminal/hiding processing state—even from a valid signed backup—
    # must be revalidated against live Drive & DOCX state before hiding or trusting completion.
    if _mark_restored_state_for_revalidation(
        parsed_files[EXPECTED_STATE_FILENAME],
        authenticated=has_manifest,
    ):
        normalized_state = json.dumps(parsed_files[EXPECTED_STATE_FILENAME], indent=2).encode("utf-8")
        _durable_write_bytes(staging_dir / EXPECTED_STATE_FILENAME, normalized_state)

    sanitized_undo = _sanitize_restored_undo_entries(parsed_files[EXPECTED_UNDO_FILENAME])
    if sanitized_undo:
        normalized_undo_bytes = json.dumps(parsed_files[EXPECTED_UNDO_FILENAME], indent=2).encode("utf-8")
        _durable_write_bytes(staging_dir / EXPECTED_UNDO_FILENAME, normalized_undo_bytes)

    try:
        StateStore(staging_dir / EXPECTED_STATE_FILENAME)
        UndoStore(staging_dir / EXPECTED_UNDO_FILENAME)
    except Exception as exc:
        return False, RestoreOutcome.INVALID_STATE_STRUCTURE, f"Staged state could not be loaded by stores: {exc}"

    return True, None, "OK"


def _resolve_legacy_grade(entry: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Infer verified Grade ('G9'/'G10') strictly from explicit legacy fields; reject conflicts."""
    import config as _cfg

    candidates: set[str] = set()
    raw_grade = entry.get("grade")
    if isinstance(raw_grade, str) and raw_grade.strip():
        g_norm = raw_grade.strip().upper()
        if g_norm not in ("G9", "G10"):
            return None, f"unrecognized legacy grade {raw_grade!r}"
        candidates.add(g_norm)

    raw_fkey = entry.get("folder_key")
    if isinstance(raw_fkey, str) and raw_fkey.strip():
        f_cfg = _cfg.FOLDERS.get(raw_fkey.strip())
        if not isinstance(f_cfg, dict) or not f_cfg.get("code"):
            return None, f"unrecognized legacy folder_key {raw_fkey!r}"
        candidates.add(str(f_cfg["code"]).strip().upper())

    raw_folder = entry.get("folder")
    if isinstance(raw_folder, str) and raw_folder.strip():
        f_norm = " ".join(raw_folder.split()).strip().lower()
        matched_grade = None
        if f_norm in ("g9", "g10"):
            matched_grade = f_norm.upper()
        else:
            matches = {
                str(val.get("code", "")).strip().upper()
                for val in _cfg.FOLDERS.values()
                if isinstance(val, dict) and str(val.get("name", "")).strip().lower() == f_norm
            }
            if len(matches) == 1:
                matched_grade = next(iter(matches))
        if not matched_grade:
            return None, f"unrecognized legacy folder name {raw_folder!r}"
        candidates.add(matched_grade)

    if not candidates and isinstance(entry.get("destination_folder_id"), str) and entry["destination_folder_id"].strip():
        target_fid = entry["destination_folder_id"].strip()
        routing_map = getattr(_cfg, "PART_ROUTING", {})
        if isinstance(routing_map, dict):
            fid_matches = {
                str(g).strip().upper()
                for g, parts in routing_map.items()
                if isinstance(parts, dict)
                for dest in parts.values()
                if isinstance(dest, dict) and str(dest.get("folder_id", "")).strip() == target_fid
            }
            if len(fid_matches) == 1:
                candidates.add(next(iter(fid_matches)))

    if len(candidates) > 1:
        return None, f"conflicting legacy grade/folder hints {sorted(candidates)}"
    if len(candidates) == 1:
        return next(iter(candidates)), None
    return None, "legacy record lacks a verifiable Grade or folder identifier"


def _check_legacy_destination_match(entry: dict[str, Any], dest: dict[str, Any]) -> Optional[str]:
    """Return an error reason if optional legacy fields disagree with resolved cumulative destination."""
    raw_part = entry.get("part_number")
    if raw_part is not None and raw_part != dest["part_number"]:
        return f"legacy part_number {raw_part!r} disagrees with cumulative Part {dest['part_number']}"
    raw_folder_id = entry.get("destination_folder_id")
    if isinstance(raw_folder_id, str) and raw_folder_id.strip() and raw_folder_id.strip() != dest["folder_id"]:
        return "legacy destination_folder_id disagrees with configured Part folder"
    raw_idx_id = entry.get("index_file_id")
    if isinstance(raw_idx_id, str) and raw_idx_id.strip() and raw_idx_id.strip() != dest["index_file_id"]:
        return "legacy index_file_id disagrees with configured Part index"
    return None


def _migrate_legacy_top_level_entry(
    rec_key: str,
    entry: dict[str, Any],
    *,
    old_status: str,
    authenticated: bool,
) -> bool:
    """Migrate a sufficiently detailed legacy record into destination needs_revalidation, else block auto-upload."""
    raw_session = entry.get("session_number") if "session_number" in entry else entry.get("session")
    if not _is_int(raw_session) or not 1 <= raw_session <= 999:
        _mark_manual_reconciliation(
            rec_key, entry, old_status=old_status,
            reason="legacy record lacks a valid session_number", authenticated=authenticated,
        )
        return True

    grade, grade_err = _resolve_legacy_grade(entry)
    if not grade:
        _mark_manual_reconciliation(
            rec_key, entry, old_status=old_status,
            reason=grade_err or "legacy record lacks verifiable Grade",
            authenticated=authenticated,
        )
        return True

    try:
        dest = resolve_destination(grade, raw_session)
    except RoutingConfigurationError as exc:
        _mark_manual_reconciliation(rec_key, entry, old_status=old_status, reason=str(exc), authenticated=authenticated)
        return True

    mismatch = _check_legacy_destination_match(entry, dest)
    if mismatch:
        _mark_manual_reconciliation(rec_key, entry, old_status=old_status, reason=mismatch, authenticated=authenticated)
        return True

    dest_record: dict[str, Any] = {
        "status": "needs_revalidation",
        "at": entry.get("at") or datetime.now(timezone.utc).isoformat(),
        "grade": grade,
        "part_number": dest["part_number"],
        "session_number": raw_session,
        "destination_folder_id": dest["folder_id"],
        "index_file_id": dest["index_file_id"],
        "video_owned": entry.get("video_owned") is True,
        "ownership_proof": entry.get("ownership_proof") if isinstance(entry.get("ownership_proof"), dict) else None,
        "_migrated_legacy": True,
    }
    for key_name in ("topic", "drive_file_id", "web_view_link", "operation_id"):
        val = entry.get(key_name)
        if isinstance(val, str) and val.strip():
            dest_record[key_name] = val
    if not authenticated:
        dest_record["_unauthenticated_restore"] = True
        entry["_unauthenticated_restore"] = True

    existing_expected = [str(g).upper() for g in entry.get("_expected_grades", []) if isinstance(g, str) and g.strip()]
    entry["_expected_grades"] = sorted(set(existing_expected + [grade]))
    entry["_destinations"] = {dest["destination_key"]: dest_record}
    entry["status"] = "needs_revalidation"
    entry["_legacy_prior_status"] = old_status
    log.info(
        "Migrated legacy restored record %s (%r) to destination %s session S%d ('needs_revalidation').",
        rec_key,
        old_status,
        dest["destination_key"],
        raw_session,
    )
    return True


def _mark_manual_reconciliation(
    rec_key: str,
    entry: dict[str, Any],
    *,
    old_status: str,
    reason: str,
    authenticated: bool,
) -> None:
    log.warning(
        "Legacy restored record %s (%r) lacks verifiable destination/session (%s); blocking auto-upload via 'manual_reconciliation'.",
        rec_key,
        old_status,
        reason,
    )
    entry["status"] = "manual_reconciliation"
    entry["_legacy_prior_status"] = old_status
    entry["_manual_reconciliation_reason"] = reason
    if not authenticated:
        entry["_unauthenticated_restore"] = True


def _mark_restored_state_for_revalidation(
    state_data: dict[str, Any],
    *,
    authenticated: bool,
) -> bool:
    """Force every restored terminal/hiding processing status into 'needs_revalidation' or 'manual_reconciliation'."""
    changed = False
    for rec_key, entry in state_data.items():
        if not isinstance(entry, dict):
            continue
        old_status = entry.get("status")
        destinations = entry.get("_destinations")
        has_destinations = isinstance(destinations, dict) and bool(destinations)

        if not has_destinations and old_status in _LEGACY_UPLOAD_CLAIM_STATUSES:
            changed = _migrate_legacy_top_level_entry(
                rec_key,
                entry,
                old_status=str(old_status),
                authenticated=authenticated,
            ) or changed
            continue

        if old_status in _RESTORED_REVALIDATION_STATUSES:
            log.info(
                "Marking restored status %r for %s as 'needs_revalidation' pending live Drive & DOCX checks.",
                old_status,
                rec_key,
            )
            entry["status"] = "needs_revalidation"
            if not authenticated:
                entry["_unauthenticated_restore"] = True
            changed = True
        if isinstance(destinations, dict):
            has_revalidation_dest = False
            for dest_key, dest in destinations.items():
                if not isinstance(dest, dict):
                    continue
                old_dest_status = dest.get("status")
                if old_dest_status in _RESTORED_REVALIDATION_STATUSES:
                    log.info(
                        "Marking restored destination status %r for %s.%s as 'needs_revalidation'.",
                        old_dest_status,
                        rec_key,
                        dest_key,
                    )
                    dest["status"] = "needs_revalidation"
                    if not authenticated:
                        dest["_unauthenticated_restore"] = True
                    changed = True
                if dest.get("status") == "needs_revalidation":
                    has_revalidation_dest = True
            if has_revalidation_dest and "status" not in entry:
                entry["status"] = "needs_revalidation"
                if not authenticated:
                    entry["_unauthenticated_restore"] = True
                changed = True
    return changed


def _downgrade_unsigned_processed_state(state_data: dict[str, Any]) -> bool:
    """Backward-compatible wrapper forcing unsigned restored states into 'needs_revalidation'."""
    return _mark_restored_state_for_revalidation(state_data, authenticated=False)


def _sanitize_restored_undo_entries(entries: list[dict[str, Any]]) -> bool:
    """Strip unauthenticated Drive action statuses/receipts and forged DOCX proofs on restore."""
    changed = False
    for entry in entries:
        has_action_state = (
            entry.get("drive_action_status") is not None
            or entry.get("drive_action_receipt") is not None
        )
        if has_action_state and not verify_entry_drive_action_receipt(entry).ok:
            log.warning(
                "Reset unverified imported Drive action status/receipt for restored Undo entry %s.",
                entry.get("id"),
            )
            entry.pop("drive_action_status", None)
            entry.pop("drive_action_at", None)
            entry.pop("drive_action_receipt", None)
            changed = True
        if entry.get("docx_undo_proof") is not None and not verify_entry_docx_undo_proof(entry).ok:
            log.warning(
                "Removed unverified imported DOCX snapshot proof for restored Undo entry %s; historical info preserved only for display.",
                entry.get("id"),
            )
            entry.pop("docx_undo_proof", None)
            changed = True
        if entry.get("docx_completion_receipt") is not None and not verify_entry_docx_completion_receipt(entry).ok:
            log.warning(
                "Removed unverified imported DOCX completion receipt for restored Undo entry %s.",
                entry.get("id"),
            )
            entry.pop("docx_completion_receipt", None)
            changed = True
        has_idx_action = (
            entry.get("index_action_status") is not None
            or entry.get("index_action_receipt") is not None
        )
        if has_idx_action and not verify_entry_index_action_receipt(entry).ok:
            log.warning(
                "Reset unverified imported index action status/receipt for restored Undo entry %s.",
                entry.get("id"),
            )
            entry.pop("index_action_status", None)
            entry.pop("index_action_at", None)
            entry.pop("index_action_receipt", None)
            changed = True
        if entry.get("gdoc_undo_proof") is not None and not verify_entry_gdoc_undo_proof(entry).ok:
            log.warning(
                "Removed unverified imported Google Docs snapshot proof for restored Undo entry %s.",
                entry.get("id"),
            )
            entry.pop("gdoc_undo_proof", None)
            changed = True
        if entry.get("gdoc_completion_receipt") is not None and not verify_entry_gdoc_completion_receipt(entry).ok:
            log.warning(
                "Removed unverified imported Google Docs completion receipt for restored Undo entry %s.",
                entry.get("id"),
            )
            entry.pop("gdoc_completion_receipt", None)
            changed = True
    return changed


def _cleanup_temp_artifacts(state_path: Path, undo_path: Path, tx_dir: Optional[Path] = None) -> None:
    """Remove transaction directory, journal, and any stray temporary restore files."""
    journal_path = _journal_path_for(state_path)
    if journal_path.exists():
        try:
            journal_path.unlink()
        except OSError:
            pass
    if tx_dir is not None and tx_dir.exists():
        shutil.rmtree(tx_dir, ignore_errors=True)
    tx_root = _tx_root_for(state_path)
    if tx_root.exists():
        try:
            if not any(tx_root.iterdir()):
                tx_root.rmdir()
        except OSError:
            pass
    for target in (state_path, undo_path):
        pattern = f".{target.name}.restore_tmp.*"
        if target.parent.exists():
            for leftover in target.parent.glob(pattern):
                try:
                    leftover.unlink()
                except OSError:
                    pass


def _perform_rollback(
    *,
    state_path: Path,
    undo_path: Path,
    rollback_state_path: Path,
    rollback_undo_path: Path,
    had_original_state: bool,
    had_original_undo: bool,
    tx_id: str,
) -> None:
    """Restore pre-transaction state files (or remove newly created files if none existed)."""
    if had_original_state:
        if not rollback_state_path.exists():
            raise FileNotFoundError(f"Missing rollback file: {rollback_state_path}")
        expected_state = rollback_state_path.read_bytes()
        if not state_path.exists() or state_path.read_bytes() != expected_state:
            _durable_copy_replace(rollback_state_path, state_path, tx_id)
    elif state_path.exists():
        state_path.unlink()
        _fsync_dir(state_path.parent)

    if had_original_undo:
        if not rollback_undo_path.exists():
            raise FileNotFoundError(f"Missing rollback file: {rollback_undo_path}")
        expected_undo = rollback_undo_path.read_bytes()
        if not undo_path.exists() or undo_path.read_bytes() != expected_undo:
            _durable_copy_replace(rollback_undo_path, undo_path, tx_id)
    elif undo_path.exists():
        undo_path.unlink()
        _fsync_dir(undo_path.parent)


def _recover_journal_locked(state_path: Path, undo_path: Path) -> RestoreResult:
    """Inspect and recover any existing restore transaction journal."""
    journal_path = _journal_path_for(state_path)
    if not journal_path.exists():
        tx_root = _tx_root_for(state_path)
        if tx_root.exists():
            shutil.rmtree(tx_root, ignore_errors=True)
        _cleanup_temp_artifacts(state_path, undo_path)
        return RestoreResult(
            outcome=RestoreOutcome.SUCCESS,
            ok=True,
            message="No incomplete restore transaction found.",
        )

    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        if not isinstance(journal, dict):
            raise ValueError("transaction journal must be a JSON object")
    except Exception as exc:
        return RestoreResult(
            outcome=RestoreOutcome.RECOVERY_REQUIRED,
            ok=False,
            message="Incomplete restore journal is unreadable; manual inspection required.",
            detail=str(exc),
        )

    tx_id = str(journal.get("tx_id") or "")
    phase = str(journal.get("phase") or "")
    tx_dir = _tx_root_for(state_path) / tx_id if tx_id else None

    if phase == "committed":
        _cleanup_temp_artifacts(state_path, undo_path, tx_dir)
        return RestoreResult(
            outcome=RestoreOutcome.RECOVERY_REQUIRED,
            ok=True,
            message="Finalized cleanup of an interrupted post-commit restore transaction.",
            recovered_action="finalized_commit",
        )

    if phase in ("prepared", "replacing", "rolling_back"):
        try:
            journal["phase"] = "rolling_back"
            _durable_write_json(journal_path, journal)
            _perform_rollback(
                state_path=Path(journal.get("state_path", state_path)),
                undo_path=Path(journal.get("undo_path", undo_path)),
                rollback_state_path=Path(journal["rollback_state_path"]),
                rollback_undo_path=Path(journal["rollback_undo_path"]),
                had_original_state=bool(journal.get("had_original_state")),
                had_original_undo=bool(journal.get("had_original_undo")),
                tx_id=tx_id or "recovery",
            )
            journal["phase"] = "rolled_back"
            _durable_write_json(journal_path, journal)
            _cleanup_temp_artifacts(state_path, undo_path, tx_dir)
            return RestoreResult(
                outcome=RestoreOutcome.RECOVERY_REQUIRED,
                ok=True,
                message="Recovered from interrupted restore transaction; previous consistent state restored.",
                recovered_action="rolled_back",
            )
        except Exception as exc:
            log.error("Restore startup recovery failed: %s", exc, exc_info=True)
            return RestoreResult(
                outcome=RestoreOutcome.RECOVERY_REQUIRED,
                ok=False,
                message="Failed to recover from interrupted restore transaction.",
                detail=str(exc),
            )

    if phase == "rolled_back":
        _cleanup_temp_artifacts(state_path, undo_path, tx_dir)
        return RestoreResult(
            outcome=RestoreOutcome.RECOVERY_REQUIRED,
            ok=True,
            message="Cleaned up completed rollback transaction journal.",
            recovered_action="rolled_back",
        )

    return RestoreResult(
        outcome=RestoreOutcome.RECOVERY_REQUIRED,
        ok=False,
        message=f"Unknown restore transaction journal phase {phase!r}.",
    )


def recover_incomplete_restore(state_path: Path, undo_path: Path) -> RestoreResult:
    """Detect and recover any incomplete restore transaction before accepting commands."""
    with _acquire_state_locks(state_path, undo_path):
        return _recover_journal_locked(state_path, undo_path)


def create_backup_archive_bytes(state_path: Path, undo_path: Path) -> bytes:
    """Create a complete, schema-valid backup ZIP containing processed.json and undo_history.json."""
    with _acquire_state_locks(state_path, undo_path):
        if state_path.exists():
            state_raw = state_path.read_text(encoding="utf-8")
            state_obj = json.loads(
                state_raw,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
            ok, _, detail = validate_processed_state_data(state_obj)
            if not ok:
                raise ValueError(f"Live processed state is invalid for backup: {detail}")
            state_bytes = state_raw.encode("utf-8")
        else:
            state_bytes = b"{}"

        if undo_path.exists():
            undo_raw = undo_path.read_text(encoding="utf-8")
            undo_obj = json.loads(
                undo_raw,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
            ok, _, detail = validate_undo_history_data(undo_obj)
            if not ok:
                raise ValueError(f"Live undo history is invalid for backup: {detail}")
            undo_bytes = undo_raw.encode("utf-8")
        else:
            undo_bytes = b"[]"

        manifest = create_backup_manifest(
            state_sha256=_sha256_bytes(state_bytes),
            undo_sha256=_sha256_bytes(undo_bytes),
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zipf:
            zipf.writestr(EXPECTED_STATE_FILENAME, state_bytes)
            zipf.writestr(EXPECTED_UNDO_FILENAME, undo_bytes)
            zipf.writestr(EXPECTED_MANIFEST_FILENAME, manifest_bytes)
        return buf.getvalue()


def restore_backup_archive(
    file_data: bytes,
    state_path: Path,
    undo_path: Path,
    *,
    filename: str = "backup.zip",
    max_archive_bytes: int = MAX_BACKUP_ARCHIVE_BYTES,
    max_entry_bytes: int = MAX_BACKUP_ENTRY_BYTES,
    max_total_bytes: int = MAX_BACKUP_TOTAL_UNCOMPRESSED_BYTES,
    allow_legacy_unsigned: bool = False,
) -> RestoreResult:
    """Validate a backup ZIP completely, then restore both state files as one atomic transaction."""
    with _acquire_state_locks(state_path, undo_path):
        journal_path = _journal_path_for(state_path)
        if journal_path.exists():
            return RestoreResult(
                outcome=RestoreOutcome.RECOVERY_REQUIRED,
                ok=False,
                message="An interrupted restore transaction requires recovery before another restore can start.",
                detail=f"Found existing transaction journal at {journal_path}",
            )

        state_path.parent.mkdir(parents=True, exist_ok=True)
        undo_path.parent.mkdir(parents=True, exist_ok=True)

        tx_id = uuid.uuid4().hex
        tx_dir = _tx_root_for(state_path) / tx_id
        staging_dir = tx_dir / "staged"
        rollback_dir = tx_dir / "rollback"

        # Phase 1: Validate archive & schemas completely inside staging before touching live files.
        ok, err_outcome, detail = _extract_and_validate_archive(
            file_data,
            staging_dir,
            max_archive_bytes=max_archive_bytes,
            max_entry_bytes=max_entry_bytes,
            max_total_bytes=max_total_bytes,
            allow_legacy_unsigned=allow_legacy_unsigned,
        )
        if not ok:
            shutil.rmtree(tx_dir, ignore_errors=True)
            tx_root = _tx_root_for(state_path)
            if tx_root.exists():
                try:
                    if not any(tx_root.iterdir()):
                        tx_root.rmdir()
                except OSError:
                    pass
            return RestoreResult(
                outcome=err_outcome or RestoreOutcome.INVALID_ARCHIVE,
                ok=False,
                message=f"Rejected backup {filename}: {detail}",
                detail=detail,
            )

        staged_state = staging_dir / EXPECTED_STATE_FILENAME
        staged_undo = staging_dir / EXPECTED_UNDO_FILENAME
        rollback_state = rollback_dir / EXPECTED_STATE_FILENAME
        rollback_undo = rollback_dir / EXPECTED_UNDO_FILENAME

        had_original_state = state_path.exists()
        had_original_undo = undo_path.exists()
        replacing_started = False

        try:
            # Phase 2: Preserve rollback copies on same filesystem as live state & write durable journal.
            rollback_dir.mkdir(parents=True, exist_ok=True)
            if had_original_state:
                _durable_write_bytes(rollback_state, state_path.read_bytes())
            if had_original_undo:
                _durable_write_bytes(rollback_undo, undo_path.read_bytes())
            _fsync_dir(rollback_dir)
            _fsync_dir(staging_dir)

            journal: dict[str, Any] = {
                "tx_id": tx_id,
                "phase": "prepared",
                "filename": filename,
                "state_path": str(state_path),
                "undo_path": str(undo_path),
                "staged_state_path": str(staged_state),
                "staged_undo_path": str(staged_undo),
                "rollback_state_path": str(rollback_state),
                "rollback_undo_path": str(rollback_undo),
                "had_original_state": had_original_state,
                "had_original_undo": had_original_undo,
                "staged_state_sha256": _sha256_bytes(staged_state.read_bytes()),
                "staged_undo_sha256": _sha256_bytes(staged_undo.read_bytes()),
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            _durable_write_json(journal_path, journal)

            # Phase 3: Enter replacing state durably, then replace both live files atomically.
            journal["phase"] = "replacing"
            _durable_write_json(journal_path, journal)
            replacing_started = True

            _durable_copy_replace(staged_state, state_path, tx_id)
            _durable_copy_replace(staged_undo, undo_path, tx_id)

            # Phase 4: Record commit durably BEFORE removing rollback & journal artifacts.
            journal["phase"] = "committed"
            _durable_write_json(journal_path, journal)
        except Exception as exc:
            log.error("Restore transaction %s failed; attempting rollback: %s", tx_id, exc, exc_info=True)
            try:
                if not replacing_started:
                    _cleanup_temp_artifacts(state_path, undo_path, tx_dir)
                    return RestoreResult(
                        outcome=RestoreOutcome.ROLLED_BACK,
                        ok=False,
                        message=f"Restore failed before live-state replacement; previous state is unchanged: {exc}",
                        detail=str(exc),
                    )
                if journal_path.exists():
                    try:
                        j = json.loads(journal_path.read_text(encoding="utf-8"))
                    except Exception:
                        j = {}
                    if isinstance(j, dict) and j.get("tx_id") == tx_id:
                        j["phase"] = "rolling_back"
                        _durable_write_json(journal_path, j)
                _perform_rollback(
                    state_path=state_path,
                    undo_path=undo_path,
                    rollback_state_path=rollback_state,
                    rollback_undo_path=rollback_undo,
                    had_original_state=had_original_state,
                    had_original_undo=had_original_undo,
                    tx_id=tx_id,
                )
                if journal_path.exists():
                    try:
                        j = json.loads(journal_path.read_text(encoding="utf-8"))
                        if isinstance(j, dict) and j.get("tx_id") == tx_id:
                            j["phase"] = "rolled_back"
                            _durable_write_json(journal_path, j)
                    except Exception:
                        pass
                _cleanup_temp_artifacts(state_path, undo_path, tx_dir)
                return RestoreResult(
                    outcome=RestoreOutcome.ROLLED_BACK,
                    ok=False,
                    message=f"Restore failed and rolled back cleanly to previous state: {exc}",
                    detail=str(exc),
                )
            except Exception as rb_exc:
                log.critical("Rollback failed for transaction %s: %s", tx_id, rb_exc, exc_info=True)
                return RestoreResult(
                    outcome=RestoreOutcome.RECOVERY_REQUIRED,
                    ok=False,
                    message=f"Restore failed and rollback could not complete: {rb_exc}",
                    detail=f"original error: {exc}; rollback error: {rb_exc}",
                )

        # Phase 5: Remove journal and rollback data only after commit is durable.
        _cleanup_temp_artifacts(state_path, undo_path, tx_dir)
        return RestoreResult(
            outcome=RestoreOutcome.SUCCESS,
            ok=True,
            message=f"Restored {EXPECTED_STATE_FILENAME} and {EXPECTED_UNDO_FILENAME} from {filename}.",
            restored_files=(EXPECTED_STATE_FILENAME, EXPECTED_UNDO_FILENAME),
        )
