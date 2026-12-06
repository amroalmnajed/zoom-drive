"""Cryptographic and live-metadata ownership verification for Drive Undo operations."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional

from googleapiclient.errors import HttpError

import config
import routing

log = logging.getLogger("zoom_to_drive")

OWNERSHIP_SCHEMA_VERSION = 1
OWNERSHIP_PURPOSE = "zoom_drive_video_ownership_v1"

DOCX_UNDO_SCHEMA_VERSION = 1
DOCX_UNDO_PURPOSE = "zoom_drive_docx_undo_v1"
DOCX_COMPLETION_SCHEMA_VERSION = 1
DOCX_COMPLETION_PURPOSE = "zoom_drive_docx_completion_v1"
DOCX_MIME = config.DOCX_INDEX_MIME
GOOGLE_DOC_MIME = config.GOOGLE_DOC_INDEX_MIME
SUPPORTED_INDEX_MIMES = frozenset({DOCX_MIME, GOOGLE_DOC_MIME})
VALID_INDEX_KINDS = frozenset({"docx", "google_doc"})

GDOC_UNDO_SCHEMA_VERSION = 1
GDOC_UNDO_PURPOSE = "zoom_drive_gdoc_undo_v1"
GDOC_COMPLETION_SCHEMA_VERSION = 1
GDOC_COMPLETION_PURPOSE = "zoom_drive_gdoc_completion_v1"

INDEX_ACTION_RECEIPT_SCHEMA_VERSION = 1
INDEX_ACTION_RECEIPT_PURPOSE = "zoom_drive_index_action_receipt_v1"
VALID_INDEX_ACTION_STATUSES = frozenset({"pending_revert", "reverted"})

BACKUP_MANIFEST_SCHEMA_VERSION = 1
BACKUP_FORMAT_VERSION = 1
BACKUP_MANIFEST_PURPOSE = "zoom_drive_backup_manifest_v1"

DRIVE_ACTION_RECEIPT_SCHEMA_VERSION = 1
DRIVE_ACTION_RECEIPT_PURPOSE = "zoom_drive_action_receipt_v1"
VALID_DRIVE_ACTION_STATUSES = frozenset({
    "pending_trash",
    "pending_delete",
    "trashed",
    "permanently_deleted",
})

OWNERSHIP_MARKER_KEY = "zoom_drive_owner"
OWNERSHIP_MARKER_VALUE = "zoom_drive_created_v1"
OPERATION_ID_KEY = "zoom_drive_op_id"
DESTINATION_FOLDER_KEY = "zoom_drive_dest_id"

DRIVE_FILE_METADATA_FIELDS = "id,name,size,webViewLink,trashed,parents,appProperties,createdTime"
DRIVE_DOCX_METADATA_FIELDS = "id,name,mimeType,parents,trashed"


class DriveRemovalOutcome(str, Enum):
    """Explicit outcome categories for verified destructive Drive operations."""

    OWNERSHIP_VERIFICATION_FAILED = "ownership_verification_failed"
    FILE_NOT_FOUND = "file_not_found"
    METADATA_UNAVAILABLE = "metadata_unavailable"
    TRASH_REJECTED = "trash_rejected"
    TRASHED = "trashed"
    ALREADY_TRASHED = "already_trashed"
    PERMANENTLY_DELETED = "permanently_deleted"
    DELETE_REJECTED = "delete_rejected"


class DocxRevertOutcome(str, Enum):
    """Explicit outcome categories for verified DOCX Undo operations."""

    VERIFICATION_FAILED = "verification_failed"
    CELL_MODIFIED = "cell_modified"
    FILE_NOT_FOUND = "file_not_found"
    METADATA_UNAVAILABLE = "metadata_unavailable"
    REVERTED = "reverted"
    NOT_FOUND_IN_DOCX = "not_found_in_docx"
    REVERT_ERROR = "revert_error"


@dataclass(frozen=True)
class OwnershipCheckResult:
    """Result of cryptographic or live-Drive metadata ownership verification."""

    ok: bool
    reason: str
    proof: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class DriveRemovalResult:
    """Structured outcome of verify_and_remove_drive_video and reconciliation."""

    outcome: DriveRemovalOutcome
    ok: bool
    message: str
    detail: str = ""


@dataclass(frozen=True)
class DocxRevertResult:
    """Structured outcome of verify_and_revert_docx_in_drive."""

    outcome: DocxRevertOutcome
    ok: bool
    message: str
    detail: str = ""


def _resolve_hmac_secret(secret: Optional[str]) -> tuple[Optional[bytes], str]:
    raw = config.UNDO_OWNERSHIP_HMAC_SECRET if secret is None else secret
    ok, key_bytes, err = config.validate_undo_ownership_hmac_secret(raw)
    if not ok or key_bytes is None:
        return None, err
    return key_bytes, "OK"


def _is_non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def build_drive_app_properties(operation_id: str, destination_folder_id: str) -> dict[str, str]:
    """Build Drive appProperties written at file creation time."""
    if not _is_non_empty_str(operation_id) or not _is_non_empty_str(destination_folder_id):
        raise ValueError("operation_id and destination_folder_id are required for Drive ownership metadata.")
    return {
        OWNERSHIP_MARKER_KEY: OWNERSHIP_MARKER_VALUE,
        OPERATION_ID_KEY: str(operation_id),
        DESTINATION_FOLDER_KEY: str(destination_folder_id),
    }


def canonical_ownership_payload(proof: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding all video-deletion target & scope fields."""
    canonical_obj = {
        "schema_version": proof["schema_version"],
        "purpose": proof["purpose"],
        "ownership_marker": proof["ownership_marker"],
        "file_id": proof["file_id"],
        "operation_id": proof["operation_id"],
        "destination_folder_id": proof["destination_folder_id"],
        "created_at": proof["created_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def hash_cell_xml(cell_xml: object, *, label: str = "cell_xml") -> str:
    """Return canonical SHA-256 hex digest of serialized DOCX cell XML blocks."""
    if (
        not isinstance(cell_xml, list)
        or not cell_xml
        or any(not isinstance(item, str) for item in cell_xml)
    ):
        raise ValueError(f"{label} must be a non-empty list of strings.")
    canonical = json.dumps(cell_xml, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def hash_original_cell_xml(original_cell_xml: object) -> str:
    """Return canonical SHA-256 hex digest of original DOCX cell XML strings."""
    return hash_cell_xml(original_cell_xml, label="original_cell_xml")


def hash_cell_snapshot(cell_snapshot: object, *, label: str = "cell_snapshot") -> str:
    """Return canonical SHA-256 hex digest of canonical Google Docs paragraph snapshots."""
    return hash_cell_xml(cell_snapshot, label=label)


VALID_DOCX_ROW_MODES = frozenset({"session", "date"})


def _normalize_docx_row_identity(row_identity_mode: object, row_date_text: object) -> tuple[str, str]:
    mode = str(row_identity_mode or "").strip().lower()
    if mode not in VALID_DOCX_ROW_MODES:
        raise ValueError(f"Unsupported row_identity_mode: {row_identity_mode!r}")
    date_txt = "" if row_date_text is None else " ".join(str(row_date_text).split()).strip()
    if mode == "date" and not date_txt:
        raise ValueError("row_date_text must be non-empty when row_identity_mode == 'date'.")
    if mode == "session" and date_txt:
        raise ValueError("row_date_text must be empty when row_identity_mode == 'session'.")
    return mode, date_txt


def canonical_docx_undo_payload(proof: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding DOCX pre-write snapshot restoration fields."""
    canonical_obj = {
        "schema_version": proof["schema_version"],
        "purpose": proof["purpose"],
        "index_file_id": proof["index_file_id"],
        "destination_folder_id": proof["destination_folder_id"],
        "operation_id": proof["operation_id"],
        "session_number": proof["session_number"],
        "row_label": proof["row_label"],
        "row_identity_mode": proof.get("row_identity_mode", "session"),
        "row_date_text": proof.get("row_date_text", ""),
        "link": proof["link"],
        "original_cell_xml_sha256": proof["original_cell_xml_sha256"],
        "created_at": proof["created_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_docx_completion_payload(receipt: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding verified post-write DOCX completion state."""
    canonical_obj = {
        "schema_version": receipt["schema_version"],
        "purpose": receipt["purpose"],
        "index_file_id": receipt["index_file_id"],
        "destination_folder_id": receipt["destination_folder_id"],
        "operation_id": receipt["operation_id"],
        "session_number": receipt["session_number"],
        "row_label": receipt["row_label"],
        "row_identity_mode": receipt.get("row_identity_mode", "session"),
        "row_date_text": receipt.get("row_date_text", ""),
        "link": receipt["link"],
        "original_cell_xml_sha256": receipt["original_cell_xml_sha256"],
        "post_cell_xml_sha256": receipt["post_cell_xml_sha256"],
        "created_at": receipt["created_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_gdoc_undo_payload(proof: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding Google Docs Stage 1 pre-write snapshot restoration fields."""
    canonical_obj = {
        "schema_version": proof["schema_version"],
        "purpose": proof["purpose"],
        "index_kind": proof["index_kind"],
        "index_file_id": proof["index_file_id"],
        "destination_folder_id": proof["destination_folder_id"],
        "operation_id": proof["operation_id"],
        "session_number": proof["session_number"],
        "row_label": proof["row_label"],
        "row_identity_mode": proof["row_identity_mode"],
        "row_date_text": proof["row_date_text"],
        "link": proof["link"],
        "pre_revision_id": proof["pre_revision_id"],
        "original_cell_snapshot_sha256": proof["original_cell_snapshot_sha256"],
        "created_at": proof["created_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_gdoc_completion_payload(receipt: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding Google Docs Stage 2 verified post-write completion state."""
    canonical_obj = {
        "schema_version": receipt["schema_version"],
        "purpose": receipt["purpose"],
        "index_kind": receipt["index_kind"],
        "index_file_id": receipt["index_file_id"],
        "destination_folder_id": receipt["destination_folder_id"],
        "operation_id": receipt["operation_id"],
        "session_number": receipt["session_number"],
        "row_label": receipt["row_label"],
        "row_identity_mode": receipt["row_identity_mode"],
        "row_date_text": receipt["row_date_text"],
        "link": receipt["link"],
        "pre_revision_id": receipt["pre_revision_id"],
        "post_revision_id": receipt["post_revision_id"],
        "original_cell_snapshot_sha256": receipt["original_cell_snapshot_sha256"],
        "post_cell_snapshot_sha256": receipt["post_cell_snapshot_sha256"],
        "created_at": receipt["created_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_index_action_receipt_payload(receipt: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding an index Undo action transition receipt."""
    canonical_obj = {
        "schema_version": receipt["schema_version"],
        "purpose": receipt["purpose"],
        "entry_id": receipt["entry_id"],
        "index_kind": receipt["index_kind"],
        "index_file_id": receipt["index_file_id"],
        "operation_id": receipt["operation_id"],
        "destination_folder_id": receipt["destination_folder_id"],
        "session_number": receipt["session_number"],
        "action_status": receipt["action_status"],
        "issued_at": receipt["issued_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_backup_manifest_payload(manifest: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding backup format version, timestamp, and file hashes."""
    files = manifest["files"]
    canonical_obj = {
        "schema_version": manifest["schema_version"],
        "backup_format_version": manifest["backup_format_version"],
        "purpose": manifest["purpose"],
        "created_at": manifest["created_at"],
        "files": {
            "processed.json": files["processed.json"],
            "undo_history.json": files["undo_history.json"],
        },
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_drive_action_receipt_payload(receipt: dict[str, Any]) -> bytes:
    """Build canonical JSON bytes binding an authenticated Drive action status receipt."""
    canonical_obj = {
        "schema_version": receipt["schema_version"],
        "purpose": receipt["purpose"],
        "entry_id": receipt["entry_id"],
        "file_id": receipt["file_id"],
        "operation_id": receipt["operation_id"],
        "destination_folder_id": receipt["destination_folder_id"],
        "action_status": receipt["action_status"],
        "issued_at": receipt["issued_at"],
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _compute_hmac_hex(key_bytes: bytes, payload: bytes) -> str:
    return hmac.new(key_bytes, payload, hashlib.sha256).hexdigest()


def _verify_hmac_proof_common(
    proof: object,
    *,
    expected_schema_version: int,
    expected_purpose: str,
    required_fields: tuple[str, ...],
    canonical_builder: Callable[[dict[str, Any]], bytes],
    secret: Optional[str],
    label: str,
) -> OwnershipCheckResult:
    key_bytes, secret_err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        return OwnershipCheckResult(False, f"HMAC secret unavailable ({secret_err}); failing closed.")

    if not isinstance(proof, dict):
        return OwnershipCheckResult(False, f"{label} is missing or not an object.")

    schema_version = proof.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != expected_schema_version:
        return OwnershipCheckResult(False, f"Unsupported {label} schema_version: {schema_version!r}.")

    if proof.get("purpose") != expected_purpose:
        return OwnershipCheckResult(False, f"Invalid {label} purpose: {proof.get('purpose')!r}.")

    for field in required_fields:
        if not _is_non_empty_str(proof.get(field)):
            return OwnershipCheckResult(False, f"{label} is missing required field {field!r}.")

    expected_sig = _compute_hmac_hex(key_bytes, canonical_builder(proof))
    provided_sig = proof.get("hmac")
    if not isinstance(provided_sig, str) or not hmac.compare_digest(expected_sig, provided_sig.lower()):
        return OwnershipCheckResult(False, f"{label} HMAC signature is invalid.")

    return OwnershipCheckResult(True, f"{label} signature verified.", proof=dict(proof))


def create_ownership_proof(
    *,
    file_id: str,
    operation_id: str,
    destination_folder_id: str,
    created_at: str,
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create a signed ownership proof for a newly created Drive file, or None if secret is invalid."""
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        log.warning("Cannot issue signed Undo ownership proof: %s", err)
        return None
    if not all(_is_non_empty_str(v) for v in (file_id, operation_id, destination_folder_id, created_at)):
        raise ValueError("All ownership proof fields must be non-empty strings.")

    proof: dict[str, Any] = {
        "schema_version": OWNERSHIP_SCHEMA_VERSION,
        "purpose": OWNERSHIP_PURPOSE,
        "ownership_marker": OWNERSHIP_MARKER_VALUE,
        "file_id": file_id,
        "operation_id": operation_id,
        "destination_folder_id": destination_folder_id,
        "created_at": created_at,
    }
    proof["hmac"] = _compute_hmac_hex(key_bytes, canonical_ownership_payload(proof))
    return proof


def verify_ownership_proof_signature(
    proof: object,
    *,
    expected_file_id: Optional[str] = None,
    expected_destination_folder_id: Optional[str] = None,
    expected_operation_id: Optional[str] = None,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify an ownership proof dictionary against the configured HMAC secret and expected bindings."""
    common = _verify_hmac_proof_common(
        proof,
        expected_schema_version=OWNERSHIP_SCHEMA_VERSION,
        expected_purpose=OWNERSHIP_PURPOSE,
        required_fields=("ownership_marker", "file_id", "operation_id", "destination_folder_id", "created_at", "hmac"),
        canonical_builder=canonical_ownership_payload,
        secret=secret,
        label="Ownership proof",
    )
    if not common.ok or not common.proof:
        return common
    verified = common.proof

    if verified.get("ownership_marker") != OWNERSHIP_MARKER_VALUE:
        return OwnershipCheckResult(False, f"Invalid ownership marker: {verified.get('ownership_marker')!r}.")
    if expected_file_id is not None and verified["file_id"] != expected_file_id:
        return OwnershipCheckResult(False, "Ownership proof file_id does not match target file_id.")
    if (
        expected_destination_folder_id is not None
        and verified["destination_folder_id"] != expected_destination_folder_id
    ):
        return OwnershipCheckResult(False, "Ownership proof destination_folder_id does not match target folder.")
    if expected_operation_id is not None and verified["operation_id"] != expected_operation_id:
        return OwnershipCheckResult(False, "Ownership proof operation_id does not match expected operation_id.")
    return common


def verify_entry_ownership_proof(
    entry: object,
    *,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify cryptographic video ownership proof stored in an Undo history entry."""
    if not isinstance(entry, dict):
        return OwnershipCheckResult(False, "Undo entry is not a valid object.")
    if entry.get("video_owned") is False or entry.get("ownership") == "pre_existing":
        return OwnershipCheckResult(False, "Entry is marked as an existing/unowned Drive file.")

    video_id = entry.get("video_id")
    dest_folder_id = entry.get("destination_folder_id")
    if not _is_non_empty_str(video_id):
        return OwnershipCheckResult(False, "Undo entry has no target video_id.")
    if not _is_non_empty_str(dest_folder_id):
        return OwnershipCheckResult(False, "Undo entry has no expected destination_folder_id.")

    entry_op_id = entry.get("operation_id")
    if entry_op_id is not None and not _is_non_empty_str(entry_op_id):
        return OwnershipCheckResult(False, "Undo entry has malformed operation_id.")

    return verify_ownership_proof_signature(
        entry.get("ownership_proof"),
        expected_file_id=video_id,
        expected_destination_folder_id=dest_folder_id,
        expected_operation_id=entry_op_id,
        secret=secret,
    )


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def create_docx_undo_proof(
    *,
    index_file_id: str,
    destination_folder_id: str,
    operation_id: str,
    session_number: int,
    row_label: str,
    link: str,
    original_cell_xml: list[str],
    created_at: str,
    row_identity_mode: str = "session",
    row_date_text: str = "",
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create a Stage 1 signed DOCX pre-write snapshot proof bound to row identity and cell XML."""
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        log.warning("Cannot issue signed DOCX snapshot proof: %s", err)
        return None
    if not all(_is_non_empty_str(v) for v in (index_file_id, destination_folder_id, operation_id, row_label, link, created_at)):
        raise ValueError("All DOCX Undo proof string fields must be non-empty.")
    if not _is_positive_int(session_number):
        raise ValueError("session_number must be a positive integer for DOCX Undo proof.")
    mode, norm_date = _normalize_docx_row_identity(row_identity_mode, row_date_text)

    proof: dict[str, Any] = {
        "schema_version": DOCX_UNDO_SCHEMA_VERSION,
        "purpose": DOCX_UNDO_PURPOSE,
        "index_file_id": index_file_id,
        "destination_folder_id": destination_folder_id,
        "operation_id": operation_id,
        "session_number": session_number,
        "row_label": row_label,
        "row_identity_mode": mode,
        "row_date_text": norm_date,
        "link": link,
        "original_cell_xml_sha256": hash_original_cell_xml(original_cell_xml),
        "created_at": created_at,
    }
    proof["hmac"] = _compute_hmac_hex(key_bytes, canonical_docx_undo_payload(proof))
    return proof


def _check_docx_proof_bindings(
    verified: dict[str, Any],
    *,
    label: str,
    expected_index_file_id: Optional[str] = None,
    expected_destination_folder_id: Optional[str] = None,
    expected_operation_id: Optional[str] = None,
    expected_session_number: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
    expected_link: Optional[str] = None,
    expected_original_cell_xml: object = None,
) -> Optional[OwnershipCheckResult]:
    mode = verified.get("row_identity_mode")
    if mode not in VALID_DOCX_ROW_MODES:
        return OwnershipCheckResult(False, f"{label} has invalid row_identity_mode {mode!r}.")
    date_txt = verified.get("row_date_text", "")
    if not isinstance(date_txt, str):
        return OwnershipCheckResult(False, f"{label} has malformed row_date_text.")
    if mode == "date" and not date_txt.strip():
        return OwnershipCheckResult(False, f"{label} date mode is missing row_date_text.")
    if mode == "session" and date_txt:
        return OwnershipCheckResult(False, f"{label} session mode must not set row_date_text.")

    str_checks = [
        (expected_index_file_id, "index_file_id", f"{label} index_file_id does not match target DOCX."),
        (expected_destination_folder_id, "destination_folder_id", f"{label} destination_folder_id does not match folder."),
        (expected_operation_id, "operation_id", f"{label} operation_id does not match entry."),
        (expected_row_label, "row_label", f"{label} row_label does not match entry row."),
        (expected_row_mode, "row_identity_mode", f"{label} row_identity_mode does not match entry."),
        (expected_row_date, "row_date_text", f"{label} row_date_text does not match entry."),
        (expected_link, "link", f"{label} link does not match entry link."),
    ]
    for expected_val, key, err_msg in str_checks:
        if expected_val is not None and verified.get(key) != expected_val:
            return OwnershipCheckResult(False, err_msg)
    if expected_session_number is not None and verified.get("session_number") != expected_session_number:
        return OwnershipCheckResult(False, f"{label} session_number does not match entry session.")
    if expected_original_cell_xml is not None:
        try:
            expected_hash = hash_original_cell_xml(expected_original_cell_xml)
        except ValueError as exc:
            return OwnershipCheckResult(False, f"DOCX Undo entry has invalid original_cell_xml: {exc}")
        if not hmac.compare_digest(expected_hash, str(verified.get("original_cell_xml_sha256", "")).lower()):
            return OwnershipCheckResult(False, f"original_cell_xml does not match signed {label} digest.")
    return None


def verify_docx_undo_proof_signature(
    proof: object,
    *,
    expected_index_file_id: Optional[str] = None,
    expected_destination_folder_id: Optional[str] = None,
    expected_operation_id: Optional[str] = None,
    expected_session_number: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
    expected_link: Optional[str] = None,
    expected_original_cell_xml: object = None,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify a Stage 1 signed DOCX pre-write snapshot proof against secret and bindings."""
    if not isinstance(proof, dict) or not _is_positive_int(proof.get("session_number")):
        return OwnershipCheckResult(False, "DOCX snapshot proof is missing a valid positive session_number.")
    common = _verify_hmac_proof_common(
        proof,
        expected_schema_version=DOCX_UNDO_SCHEMA_VERSION,
        expected_purpose=DOCX_UNDO_PURPOSE,
        required_fields=(
            "index_file_id",
            "destination_folder_id",
            "operation_id",
            "row_label",
            "row_identity_mode",
            "link",
            "original_cell_xml_sha256",
            "created_at",
            "hmac",
        ),
        canonical_builder=canonical_docx_undo_payload,
        secret=secret,
        label="DOCX snapshot proof",
    )
    if not common.ok or not common.proof:
        return common
    err = _check_docx_proof_bindings(
        common.proof,
        label="DOCX snapshot proof",
        expected_index_file_id=expected_index_file_id,
        expected_destination_folder_id=expected_destination_folder_id,
        expected_operation_id=expected_operation_id,
        expected_session_number=expected_session_number,
        expected_row_label=expected_row_label,
        expected_row_mode=expected_row_mode,
        expected_row_date=expected_row_date,
        expected_link=expected_link,
        expected_original_cell_xml=expected_original_cell_xml,
    )
    return err if err is not None else common


def create_docx_completion_receipt(
    *,
    index_file_id: str,
    destination_folder_id: str,
    operation_id: str,
    session_number: int,
    row_label: str,
    link: str,
    original_cell_xml: list[str],
    post_cell_xml: list[str],
    created_at: str,
    row_identity_mode: str = "session",
    row_date_text: str = "",
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create Stage 2 signed DOCX completion receipt bound to verified post-write cell XML."""
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        log.warning("Cannot issue signed DOCX completion receipt: %s", err)
        return None
    if not all(_is_non_empty_str(v) for v in (index_file_id, destination_folder_id, operation_id, row_label, link, created_at)):
        raise ValueError("All DOCX completion receipt string fields must be non-empty.")
    if not _is_positive_int(session_number):
        raise ValueError("session_number must be a positive integer for DOCX completion receipt.")
    mode, norm_date = _normalize_docx_row_identity(row_identity_mode, row_date_text)

    receipt: dict[str, Any] = {
        "schema_version": DOCX_COMPLETION_SCHEMA_VERSION,
        "purpose": DOCX_COMPLETION_PURPOSE,
        "index_file_id": index_file_id,
        "destination_folder_id": destination_folder_id,
        "operation_id": operation_id,
        "session_number": session_number,
        "row_label": row_label,
        "row_identity_mode": mode,
        "row_date_text": norm_date,
        "link": link,
        "original_cell_xml_sha256": hash_cell_xml(original_cell_xml, label="original_cell_xml"),
        "post_cell_xml_sha256": hash_cell_xml(post_cell_xml, label="post_cell_xml"),
        "created_at": created_at,
    }
    receipt["hmac"] = _compute_hmac_hex(key_bytes, canonical_docx_completion_payload(receipt))
    return receipt


def verify_docx_completion_receipt_signature(
    receipt: object,
    *,
    expected_index_file_id: Optional[str] = None,
    expected_destination_folder_id: Optional[str] = None,
    expected_operation_id: Optional[str] = None,
    expected_session_number: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
    expected_link: Optional[str] = None,
    expected_original_cell_xml: object = None,
    expected_post_cell_xml: object = None,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify Stage 2 signed DOCX completion receipt against secret and post-write state."""
    if not isinstance(receipt, dict) or not _is_positive_int(receipt.get("session_number")):
        return OwnershipCheckResult(False, "DOCX completion receipt is missing a valid positive session_number.")
    common = _verify_hmac_proof_common(
        receipt,
        expected_schema_version=DOCX_COMPLETION_SCHEMA_VERSION,
        expected_purpose=DOCX_COMPLETION_PURPOSE,
        required_fields=(
            "index_file_id",
            "destination_folder_id",
            "operation_id",
            "row_label",
            "row_identity_mode",
            "link",
            "original_cell_xml_sha256",
            "post_cell_xml_sha256",
            "created_at",
            "hmac",
        ),
        canonical_builder=canonical_docx_completion_payload,
        secret=secret,
        label="DOCX completion receipt",
    )
    if not common.ok or not common.proof:
        return common
    err = _check_docx_proof_bindings(
        common.proof,
        label="DOCX completion receipt",
        expected_index_file_id=expected_index_file_id,
        expected_destination_folder_id=expected_destination_folder_id,
        expected_operation_id=expected_operation_id,
        expected_session_number=expected_session_number,
        expected_row_label=expected_row_label,
        expected_row_mode=expected_row_mode,
        expected_row_date=expected_row_date,
        expected_link=expected_link,
        expected_original_cell_xml=expected_original_cell_xml,
    )
    if err is not None:
        return err
    if expected_post_cell_xml is not None:
        try:
            expected_post_hash = hash_cell_xml(expected_post_cell_xml, label="post_cell_xml")
        except ValueError as exc:
            return OwnershipCheckResult(False, f"DOCX Undo entry has invalid post_cell_xml: {exc}")
        if not hmac.compare_digest(expected_post_hash, common.proof["post_cell_xml_sha256"].lower()):
            return OwnershipCheckResult(False, "post_cell_xml does not match signed DOCX completion receipt digest.")
    return common


def _validate_docx_entry_fields(entry: object) -> tuple[Optional[dict[str, Any]], Optional[OwnershipCheckResult]]:
    if not isinstance(entry, dict):
        return None, OwnershipCheckResult(False, "Undo entry is not a valid object.")
    if entry.get("docx_updated") is not True:
        return None, OwnershipCheckResult(False, "Undo entry does not record a DOCX update.")
    req = (entry.get("docx_id"), entry.get("destination_folder_id"), entry.get("link"), entry.get("operation_id"), entry.get("docx_row_label"))
    if not all(_is_non_empty_str(v) for v in req) or not _is_positive_int(entry.get("session")):
        return None, OwnershipCheckResult(False, "DOCX Undo entry is missing required docx_id, folder, operation_id, session, row_label, or link.")
    return entry, None


def verify_entry_docx_undo_proof(
    entry: object,
    *,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify Stage 1 signed DOCX pre-write snapshot proof stored in an Undo entry."""
    valid_entry, err = _validate_docx_entry_fields(entry)
    if err is not None:
        return err
    assert valid_entry is not None
    expected_mode = valid_entry.get("docx_row_mode")
    expected_date = valid_entry.get("docx_row_date")
    if expected_mode is None:
        expected_mode = "session"
        expected_date = ""
    return verify_docx_undo_proof_signature(
        valid_entry.get("docx_undo_proof"),
        expected_index_file_id=valid_entry["docx_id"],
        expected_destination_folder_id=valid_entry["destination_folder_id"],
        expected_operation_id=valid_entry["operation_id"],
        expected_session_number=valid_entry["session"],
        expected_row_label=valid_entry["docx_row_label"],
        expected_row_mode=expected_mode,
        expected_row_date=expected_date,
        expected_link=valid_entry["link"],
        expected_original_cell_xml=valid_entry.get("original_cell_xml"),
        secret=secret,
    )


def verify_entry_docx_completion_receipt(
    entry: object,
    *,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify Stage 2 signed DOCX post-write completion receipt stored in an Undo entry."""
    valid_entry, err = _validate_docx_entry_fields(entry)
    if err is not None:
        return err
    assert valid_entry is not None
    if not valid_entry.get("post_cell_xml"):
        return OwnershipCheckResult(False, "DOCX Undo entry is missing post_cell_xml completion state.")
    expected_mode = valid_entry.get("docx_row_mode")
    expected_date = valid_entry.get("docx_row_date")
    if expected_mode is None:
        expected_mode = "session"
        expected_date = ""
    return verify_docx_completion_receipt_signature(
        valid_entry.get("docx_completion_receipt"),
        expected_index_file_id=valid_entry["docx_id"],
        expected_destination_folder_id=valid_entry["destination_folder_id"],
        expected_operation_id=valid_entry["operation_id"],
        expected_session_number=valid_entry["session"],
        expected_row_label=valid_entry["docx_row_label"],
        expected_row_mode=expected_mode,
        expected_row_date=expected_date,
        expected_link=valid_entry["link"],
        expected_original_cell_xml=valid_entry.get("original_cell_xml"),
        expected_post_cell_xml=valid_entry.get("post_cell_xml"),
        secret=secret,
    )


def verify_entry_docx_undo_authorization(
    entry: object,
    *,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Require BOTH Stage 1 snapshot proof and Stage 2 completion receipt before permitting DOCX Undo."""
    snap_res = verify_entry_docx_undo_proof(entry, secret=secret)
    if not snap_res.ok or not snap_res.proof:
        return snap_res
    comp_res = verify_entry_docx_completion_receipt(entry, secret=secret)
    if not comp_res.ok or not comp_res.proof:
        return comp_res
    if snap_res.proof["original_cell_xml_sha256"] != comp_res.proof["original_cell_xml_sha256"]:
        return OwnershipCheckResult(False, "DOCX snapshot proof and completion receipt disagree on original_cell_xml.")
    if (
        snap_res.proof["row_identity_mode"] != comp_res.proof["row_identity_mode"]
        or snap_res.proof["row_date_text"] != comp_res.proof["row_date_text"]
    ):
        return OwnershipCheckResult(False, "DOCX snapshot proof and completion receipt disagree on row identity.")
    return comp_res


def create_gdoc_undo_proof(
    *,
    index_file_id: str,
    destination_folder_id: str,
    operation_id: str,
    session_number: int,
    row_label: str,
    link: str,
    pre_revision_id: str,
    original_cell_snapshot: list[str],
    created_at: str,
    row_identity_mode: str = "session",
    row_date_text: str = "",
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create Stage 1 signed Google Docs pre-write snapshot proof bound to revisionId and cell content."""
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        log.warning("Cannot issue signed Google Docs snapshot proof: %s", err)
        return None
    req_strs = (index_file_id, destination_folder_id, operation_id, row_label, link, pre_revision_id, created_at)
    if not all(_is_non_empty_str(v) for v in req_strs):
        raise ValueError("All Google Docs Undo proof string fields must be non-empty.")
    if not _is_positive_int(session_number):
        raise ValueError("session_number must be a positive integer for Google Docs Undo proof.")
    mode, norm_date = _normalize_docx_row_identity(row_identity_mode, row_date_text)
    proof: dict[str, Any] = {
        "schema_version": GDOC_UNDO_SCHEMA_VERSION,
        "purpose": GDOC_UNDO_PURPOSE,
        "index_kind": "google_doc",
        "index_file_id": index_file_id,
        "destination_folder_id": destination_folder_id,
        "operation_id": operation_id,
        "session_number": session_number,
        "row_label": row_label,
        "row_identity_mode": mode,
        "row_date_text": norm_date,
        "link": link,
        "pre_revision_id": pre_revision_id,
        "original_cell_snapshot_sha256": hash_cell_snapshot(original_cell_snapshot, label="original_cell_snapshot"),
        "created_at": created_at,
    }
    proof["hmac"] = _compute_hmac_hex(key_bytes, canonical_gdoc_undo_payload(proof))
    return proof


def verify_gdoc_undo_proof_signature(
    proof: object,
    *,
    expected_index_file_id: Optional[str] = None,
    expected_destination_folder_id: Optional[str] = None,
    expected_operation_id: Optional[str] = None,
    expected_session_number: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
    expected_link: Optional[str] = None,
    expected_pre_revision_id: Optional[str] = None,
    expected_original_cell_snapshot: object = None,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify Stage 1 signed Google Docs pre-write snapshot proof against secret and bindings."""
    if not isinstance(proof, dict) or not _is_positive_int(proof.get("session_number")):
        return OwnershipCheckResult(False, "Google Docs snapshot proof is missing a valid positive session_number.")
    common = _verify_hmac_proof_common(
        proof,
        expected_schema_version=GDOC_UNDO_SCHEMA_VERSION,
        expected_purpose=GDOC_UNDO_PURPOSE,
        required_fields=(
            "index_kind", "index_file_id", "destination_folder_id", "operation_id",
            "row_label", "row_identity_mode", "link", "pre_revision_id",
            "original_cell_snapshot_sha256", "created_at", "hmac",
        ),
        canonical_builder=canonical_gdoc_undo_payload,
        secret=secret,
        label="Google Docs snapshot proof",
    )
    if not common.ok or not common.proof:
        return common
    verified = common.proof
    if verified.get("index_kind") != "google_doc":
        return OwnershipCheckResult(False, "Google Docs snapshot proof has invalid index_kind.")
    if expected_pre_revision_id is not None and verified.get("pre_revision_id") != expected_pre_revision_id:
        return OwnershipCheckResult(False, "Google Docs snapshot proof pre_revision_id does not match entry.")
    err = _check_docx_proof_bindings(
        verified,
        label="Google Docs snapshot proof",
        expected_index_file_id=expected_index_file_id,
        expected_destination_folder_id=expected_destination_folder_id,
        expected_operation_id=expected_operation_id,
        expected_session_number=expected_session_number,
        expected_row_label=expected_row_label,
        expected_row_mode=expected_row_mode,
        expected_row_date=expected_row_date,
        expected_link=expected_link,
    )
    if err is not None:
        return err
    if expected_original_cell_snapshot is not None:
        try:
            expected_hash = hash_cell_snapshot(expected_original_cell_snapshot, label="original_cell_snapshot")
        except ValueError as exc:
            return OwnershipCheckResult(False, f"Google Docs Undo entry has invalid original_cell_snapshot: {exc}")
        if not hmac.compare_digest(expected_hash, verified["original_cell_snapshot_sha256"].lower()):
            return OwnershipCheckResult(False, "original_cell_snapshot does not match signed Google Docs snapshot proof.")
    return common


def create_gdoc_completion_receipt(
    *,
    index_file_id: str,
    destination_folder_id: str,
    operation_id: str,
    session_number: int,
    row_label: str,
    link: str,
    pre_revision_id: str,
    post_revision_id: str,
    original_cell_snapshot: list[str],
    post_cell_snapshot: list[str],
    created_at: str,
    row_identity_mode: str = "session",
    row_date_text: str = "",
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create Stage 2 signed Google Docs completion receipt bound to read-back cell content."""
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        log.warning("Cannot issue signed Google Docs completion receipt: %s", err)
        return None
    req_strs = (
        index_file_id, destination_folder_id, operation_id, row_label,
        link, pre_revision_id, post_revision_id, created_at,
    )
    if not all(_is_non_empty_str(v) for v in req_strs):
        raise ValueError("All Google Docs completion receipt string fields must be non-empty.")
    if not _is_positive_int(session_number):
        raise ValueError("session_number must be a positive integer for Google Docs completion receipt.")
    mode, norm_date = _normalize_docx_row_identity(row_identity_mode, row_date_text)
    receipt: dict[str, Any] = {
        "schema_version": GDOC_COMPLETION_SCHEMA_VERSION,
        "purpose": GDOC_COMPLETION_PURPOSE,
        "index_kind": "google_doc",
        "index_file_id": index_file_id,
        "destination_folder_id": destination_folder_id,
        "operation_id": operation_id,
        "session_number": session_number,
        "row_label": row_label,
        "row_identity_mode": mode,
        "row_date_text": norm_date,
        "link": link,
        "pre_revision_id": pre_revision_id,
        "post_revision_id": post_revision_id,
        "original_cell_snapshot_sha256": hash_cell_snapshot(original_cell_snapshot, label="original_cell_snapshot"),
        "post_cell_snapshot_sha256": hash_cell_snapshot(post_cell_snapshot, label="post_cell_snapshot"),
        "created_at": created_at,
    }
    receipt["hmac"] = _compute_hmac_hex(key_bytes, canonical_gdoc_completion_payload(receipt))
    return receipt


def verify_gdoc_completion_receipt_signature(
    receipt: object,
    *,
    expected_index_file_id: Optional[str] = None,
    expected_destination_folder_id: Optional[str] = None,
    expected_operation_id: Optional[str] = None,
    expected_session_number: Optional[int] = None,
    expected_row_label: Optional[str] = None,
    expected_row_mode: Optional[str] = None,
    expected_row_date: Optional[str] = None,
    expected_link: Optional[str] = None,
    expected_pre_revision_id: Optional[str] = None,
    expected_post_revision_id: Optional[str] = None,
    expected_original_cell_snapshot: object = None,
    expected_post_cell_snapshot: object = None,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify Stage 2 signed Google Docs completion receipt against secret and read-back state."""
    if not isinstance(receipt, dict) or not _is_positive_int(receipt.get("session_number")):
        return OwnershipCheckResult(False, "Google Docs completion receipt is missing a valid positive session_number.")
    common = _verify_hmac_proof_common(
        receipt,
        expected_schema_version=GDOC_COMPLETION_SCHEMA_VERSION,
        expected_purpose=GDOC_COMPLETION_PURPOSE,
        required_fields=(
            "index_kind", "index_file_id", "destination_folder_id", "operation_id",
            "row_label", "row_identity_mode", "link", "pre_revision_id",
            "post_revision_id", "original_cell_snapshot_sha256",
            "post_cell_snapshot_sha256", "created_at", "hmac",
        ),
        canonical_builder=canonical_gdoc_completion_payload,
        secret=secret,
        label="Google Docs completion receipt",
    )
    if not common.ok or not common.proof:
        return common
    verified = common.proof
    if verified.get("index_kind") != "google_doc":
        return OwnershipCheckResult(False, "Google Docs completion receipt has invalid index_kind.")
    if expected_pre_revision_id is not None and verified.get("pre_revision_id") != expected_pre_revision_id:
        return OwnershipCheckResult(False, "Google Docs completion receipt pre_revision_id does not match entry.")
    if expected_post_revision_id is not None and verified.get("post_revision_id") != expected_post_revision_id:
        return OwnershipCheckResult(False, "Google Docs completion receipt post_revision_id does not match entry.")
    err = _check_docx_proof_bindings(
        verified,
        label="Google Docs completion receipt",
        expected_index_file_id=expected_index_file_id,
        expected_destination_folder_id=expected_destination_folder_id,
        expected_operation_id=expected_operation_id,
        expected_session_number=expected_session_number,
        expected_row_label=expected_row_label,
        expected_row_mode=expected_row_mode,
        expected_row_date=expected_row_date,
        expected_link=expected_link,
    )
    if err is not None:
        return err
    for field_val, hash_key, lbl in (
        (expected_original_cell_snapshot, "original_cell_snapshot_sha256", "original_cell_snapshot"),
        (expected_post_cell_snapshot, "post_cell_snapshot_sha256", "post_cell_snapshot"),
    ):
        if field_val is not None:
            try:
                expected_hash = hash_cell_snapshot(field_val, label=lbl)
            except ValueError as exc:
                return OwnershipCheckResult(False, f"Google Docs Undo entry has invalid {lbl}: {exc}")
            if not hmac.compare_digest(expected_hash, verified[hash_key].lower()):
                return OwnershipCheckResult(False, f"{lbl} does not match signed Google Docs completion receipt.")
    return common


def resolve_entry_index_kind(entry: object) -> tuple[Optional[str], str]:
    """Determine 'docx' or 'google_doc' strictly, rejecting mixed or invalid index fields."""
    if not isinstance(entry, dict):
        return None, "Undo entry is not a valid object."
    has_gdoc_fields = any(
        bool(entry.get(k))
        for k in ("gdoc_undo_proof", "gdoc_completion_receipt", "original_cell_snapshot", "post_cell_snapshot", "gdoc_pre_revision_id", "gdoc_post_revision_id")
    )
    has_docx_fields = any(
        bool(entry.get(k))
        for k in ("docx_undo_proof", "docx_completion_receipt", "original_cell_xml", "post_cell_xml")
    )
    raw_kind = entry.get("index_kind")
    if raw_kind is not None:
        if raw_kind not in VALID_INDEX_KINDS:
            return None, f"Unsupported index_kind {raw_kind!r}."
        if raw_kind == "google_doc" and has_docx_fields:
            return None, "Google Docs Undo entry cannot carry binary DOCX proof or XML fields."
        if raw_kind == "docx" and has_gdoc_fields:
            return None, "Binary DOCX Undo entry cannot carry Google Docs proof or snapshot fields."
        return str(raw_kind), "OK"
    if has_gdoc_fields and has_docx_fields:
        return None, "Undo entry mixes binary DOCX and Google Docs snapshot fields."
    if has_gdoc_fields:
        return "google_doc", "OK"
    return "docx", "OK"


def verify_entry_gdoc_undo_proof(entry: object, *, secret: Optional[str] = None) -> OwnershipCheckResult:
    """Verify Stage 1 signed Google Docs pre-write snapshot proof stored in an Undo entry."""
    valid_entry, err = _validate_docx_entry_fields(entry)
    if err is not None:
        return err
    assert valid_entry is not None
    expected_mode = valid_entry.get("docx_row_mode")
    expected_date = valid_entry.get("docx_row_date")
    if expected_mode is None:
        expected_mode, expected_date = "session", ""
    return verify_gdoc_undo_proof_signature(
        valid_entry.get("gdoc_undo_proof"),
        expected_index_file_id=valid_entry["docx_id"],
        expected_destination_folder_id=valid_entry["destination_folder_id"],
        expected_operation_id=valid_entry["operation_id"],
        expected_session_number=valid_entry["session"],
        expected_row_label=valid_entry["docx_row_label"],
        expected_row_mode=expected_mode,
        expected_row_date=expected_date,
        expected_link=valid_entry["link"],
        expected_pre_revision_id=valid_entry.get("gdoc_pre_revision_id"),
        expected_original_cell_snapshot=valid_entry.get("original_cell_snapshot"),
        secret=secret,
    )


def verify_entry_gdoc_completion_receipt(entry: object, *, secret: Optional[str] = None) -> OwnershipCheckResult:
    """Verify Stage 2 signed Google Docs post-write completion receipt stored in an Undo entry."""
    valid_entry, err = _validate_docx_entry_fields(entry)
    if err is not None:
        return err
    assert valid_entry is not None
    if not valid_entry.get("post_cell_snapshot"):
        return OwnershipCheckResult(False, "Google Docs Undo entry is missing post_cell_snapshot completion state.")
    expected_mode = valid_entry.get("docx_row_mode")
    expected_date = valid_entry.get("docx_row_date")
    if expected_mode is None:
        expected_mode, expected_date = "session", ""
    return verify_gdoc_completion_receipt_signature(
        valid_entry.get("gdoc_completion_receipt"),
        expected_index_file_id=valid_entry["docx_id"],
        expected_destination_folder_id=valid_entry["destination_folder_id"],
        expected_operation_id=valid_entry["operation_id"],
        expected_session_number=valid_entry["session"],
        expected_row_label=valid_entry["docx_row_label"],
        expected_row_mode=expected_mode,
        expected_row_date=expected_date,
        expected_link=valid_entry["link"],
        expected_pre_revision_id=valid_entry.get("gdoc_pre_revision_id"),
        expected_post_revision_id=valid_entry.get("gdoc_post_revision_id"),
        expected_original_cell_snapshot=valid_entry.get("original_cell_snapshot"),
        expected_post_cell_snapshot=valid_entry.get("post_cell_snapshot"),
        secret=secret,
    )


def verify_entry_gdoc_undo_authorization(entry: object, *, secret: Optional[str] = None) -> OwnershipCheckResult:
    """Require BOTH Stage 1 snapshot proof and Stage 2 completion receipt before Google Docs Undo."""
    snap_res = verify_entry_gdoc_undo_proof(entry, secret=secret)
    if not snap_res.ok or not snap_res.proof:
        return snap_res
    comp_res = verify_entry_gdoc_completion_receipt(entry, secret=secret)
    if not comp_res.ok or not comp_res.proof:
        return comp_res
    if snap_res.proof["original_cell_snapshot_sha256"] != comp_res.proof["original_cell_snapshot_sha256"]:
        return OwnershipCheckResult(False, "Google Docs snapshot proof and completion receipt disagree on cell content.")
    if snap_res.proof["pre_revision_id"] != comp_res.proof["pre_revision_id"]:
        return OwnershipCheckResult(False, "Google Docs snapshot proof and completion receipt disagree on pre_revision_id.")
    if (
        snap_res.proof["row_identity_mode"] != comp_res.proof["row_identity_mode"]
        or snap_res.proof["row_date_text"] != comp_res.proof["row_date_text"]
    ):
        return OwnershipCheckResult(False, "Google Docs snapshot proof and completion receipt disagree on row identity.")
    return comp_res


def verify_entry_index_undo_authorization(entry: object, *, secret: Optional[str] = None) -> OwnershipCheckResult:
    """Verify two-stage index Undo authorization for either binary DOCX or native Google Docs."""
    kind, kind_err = resolve_entry_index_kind(entry)
    if kind is None:
        return OwnershipCheckResult(False, kind_err)
    if kind == "google_doc":
        return verify_entry_gdoc_undo_authorization(entry, secret=secret)
    return verify_entry_docx_undo_authorization(entry, secret=secret)


def create_index_action_receipt(
    *,
    entry: dict[str, Any],
    action_status: str,
    issued_at: str,
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create a signed receipt binding an index Undo action transition."""
    if action_status not in VALID_INDEX_ACTION_STATUSES:
        raise ValueError(f"Unsupported index action status: {action_status!r}")
    auth = verify_entry_index_undo_authorization(entry, secret=secret)
    if not auth.ok:
        return None
    kind, _ = resolve_entry_index_kind(entry)
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None or kind is None:
        return None
    entry_id = entry.get("id")
    index_id = entry.get("docx_id")
    operation_id = entry.get("operation_id")
    dest_folder_id = entry.get("destination_folder_id")
    session_num = entry.get("session")
    if not all(_is_non_empty_str(v) for v in (entry_id, index_id, operation_id, dest_folder_id, issued_at)) or not _is_positive_int(session_num):
        raise ValueError("Missing required entry fields for index action receipt.")
    receipt: dict[str, Any] = {
        "schema_version": INDEX_ACTION_RECEIPT_SCHEMA_VERSION,
        "purpose": INDEX_ACTION_RECEIPT_PURPOSE,
        "entry_id": entry_id,
        "index_kind": kind,
        "index_file_id": index_id,
        "operation_id": operation_id,
        "destination_folder_id": dest_folder_id,
        "session_number": session_num,
        "action_status": action_status,
        "issued_at": issued_at,
    }
    receipt["hmac"] = _compute_hmac_hex(key_bytes, canonical_index_action_receipt_payload(receipt))
    return receipt


def verify_entry_index_action_receipt(entry: object, *, secret: Optional[str] = None) -> OwnershipCheckResult:
    """Verify Stage 1/2 authorization plus signed index_action_receipt on an Undo entry."""
    auth = verify_entry_index_undo_authorization(entry, secret=secret)
    if not auth.ok:
        return auth
    assert isinstance(entry, dict)
    kind, kind_err = resolve_entry_index_kind(entry)
    if kind is None:
        return OwnershipCheckResult(False, kind_err)
    action_status = entry.get("index_action_status")
    if action_status not in VALID_INDEX_ACTION_STATUSES:
        return OwnershipCheckResult(False, f"Unrecognized or missing index_action_status: {action_status!r}.")
    if not _is_non_empty_str(entry.get("id")):
        return OwnershipCheckResult(False, "Undo entry has no id for index action receipt binding.")
    common = _verify_hmac_proof_common(
        entry.get("index_action_receipt"),
        expected_schema_version=INDEX_ACTION_RECEIPT_SCHEMA_VERSION,
        expected_purpose=INDEX_ACTION_RECEIPT_PURPOSE,
        required_fields=(
            "entry_id", "index_kind", "index_file_id", "operation_id",
            "destination_folder_id", "action_status", "issued_at", "hmac",
        ),
        canonical_builder=canonical_index_action_receipt_payload,
        secret=secret,
        label="Index action receipt",
    )
    if not common.ok or not common.proof:
        return common
    v = common.proof
    if not _is_positive_int(v.get("session_number")) or v.get("session_number") != entry.get("session"):
        return OwnershipCheckResult(False, "Index action receipt session_number does not match Undo entry.")
    checks = (
        (v["entry_id"] == entry.get("id"), "Index action receipt entry_id does not match Undo entry."),
        (v["index_kind"] == kind, "Index action receipt index_kind does not match Undo entry."),
        (v["index_file_id"] == entry.get("docx_id"), "Index action receipt index_file_id does not match Undo entry."),
        (v["operation_id"] == entry.get("operation_id"), "Index action receipt operation_id does not match Undo entry."),
        (v["destination_folder_id"] == entry.get("destination_folder_id"), "Index action receipt destination_folder_id does not match entry."),
        (v["action_status"] == action_status, "Index action receipt status does not match claimed status."),
    )
    for matches, msg in checks:
        if not matches:
            return OwnershipCheckResult(False, msg)
    return common


def create_backup_manifest(
    *,
    state_sha256: str,
    undo_sha256: str,
    created_at: str,
    secret: Optional[str] = None,
) -> dict[str, Any]:
    """Create an HMAC-signed manifest authenticating backup format version and file SHA-256 digests."""
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        raise ValueError(f"Cannot sign backup manifest: {err}")
    if not all(_is_non_empty_str(v) for v in (state_sha256, undo_sha256, created_at)):
        raise ValueError("state_sha256, undo_sha256, and created_at are required to sign backup manifest.")
    manifest: dict[str, Any] = {
        "schema_version": BACKUP_MANIFEST_SCHEMA_VERSION,
        "backup_format_version": BACKUP_FORMAT_VERSION,
        "purpose": BACKUP_MANIFEST_PURPOSE,
        "created_at": created_at,
        "files": {
            "processed.json": state_sha256.lower(),
            "undo_history.json": undo_sha256.lower(),
        },
    }
    manifest["hmac"] = _compute_hmac_hex(key_bytes, canonical_backup_manifest_payload(manifest))
    return manifest


def verify_backup_manifest(
    manifest: object,
    *,
    expected_state_sha256: str,
    expected_undo_sha256: str,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify backup manifest version, HMAC signature, and both state file SHA-256 hashes."""
    if not isinstance(manifest, dict):
        return OwnershipCheckResult(False, "Backup manifest is not a JSON object.")
    fmt_ver = manifest.get("backup_format_version")
    if isinstance(fmt_ver, bool) or fmt_ver != BACKUP_FORMAT_VERSION:
        return OwnershipCheckResult(False, f"Unsupported backup_format_version: {fmt_ver!r}.")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files.keys()) != {"processed.json", "undo_history.json"}:
        return OwnershipCheckResult(False, "Backup manifest must cover processed.json and undo_history.json.")
    if not all(_is_non_empty_str(files.get(k)) for k in ("processed.json", "undo_history.json")):
        return OwnershipCheckResult(False, "Backup manifest contains empty or invalid file digests.")

    common = _verify_hmac_proof_common(
        manifest,
        expected_schema_version=BACKUP_MANIFEST_SCHEMA_VERSION,
        expected_purpose=BACKUP_MANIFEST_PURPOSE,
        required_fields=("created_at", "hmac"),
        canonical_builder=canonical_backup_manifest_payload,
        secret=secret,
        label="Backup manifest",
    )
    if not common.ok:
        return common
    if not hmac.compare_digest(expected_state_sha256.lower(), str(files["processed.json"]).lower()):
        return OwnershipCheckResult(False, "processed.json does not match signed backup manifest SHA-256.")
    if not hmac.compare_digest(expected_undo_sha256.lower(), str(files["undo_history.json"]).lower()):
        return OwnershipCheckResult(False, "undo_history.json does not match signed backup manifest SHA-256.")
    return common


def _resolve_grade_for_entry(entry: dict[str, Any]) -> tuple[Optional[str], str]:
    folder_key = entry.get("folder_key")
    grade_raw = entry.get("grade")
    if folder_key not in config.FOLDERS and _is_non_empty_str(grade_raw):
        target_code = str(grade_raw).upper().strip()
        folder_key = next(
            (key for key, value in config.FOLDERS.items() if str(value.get("code", "")).upper() == target_code),
            None,
        )
    if folder_key not in config.FOLDERS:
        return None, "Undo entry has no verified Grade account mapping."
    grade = str(config.FOLDERS[folder_key].get("code", "")).upper().strip()
    if _is_non_empty_str(grade_raw) and str(grade_raw).upper().strip() != grade:
        return None, f"Undo entry grade {grade_raw!r} conflicts with folder_key {folder_key!r} ({grade})."
    return grade, "OK"


def verify_configured_docx_target(
    entry: object,
    proof: Optional[dict[str, Any]] = None,
) -> OwnershipCheckResult:
    """Verify the DOCX target matches the configured Grade/Part folder and index document ID."""
    if not isinstance(entry, dict):
        return OwnershipCheckResult(False, "Undo entry is not a valid object.")
    grade, grade_err = _resolve_grade_for_entry(entry)
    if grade is None:
        return OwnershipCheckResult(False, grade_err)

    session_num = entry.get("session")
    part_num = entry.get("part_number")
    if session_num is not None:
        try:
            configured = routing.resolve_destination(grade, session_num)
        except Exception as exc:
            return OwnershipCheckResult(False, f"Configured Grade/Part index lookup failed: {exc}")
        if part_num is not None and part_num != configured["part_number"]:
            return OwnershipCheckResult(False, "Undo entry part_number disagrees with configured session Part.")
    elif isinstance(part_num, int) and not isinstance(part_num, bool) and part_num >= 1:
        part_entry = routing._part_map(grade).get(str(part_num))
        if not isinstance(part_entry, dict):
            return OwnershipCheckResult(False, f"{grade} Part {part_num} is not configured in PART_ROUTING.")
        configured = {
            "folder_id": str(part_entry.get("folder_id", "")).strip(),
            "index_file_id": str(part_entry.get("index_file_id", "")).strip(),
        }
    else:
        return OwnershipCheckResult(False, "Undo entry lacks a valid session or part_number for index verification.")

    cfg_folder = configured.get("folder_id", "")
    cfg_index = configured.get("index_file_id", "")
    if not _is_non_empty_str(cfg_folder) or cfg_folder.startswith("YOUR_"):
        return OwnershipCheckResult(False, f"{grade} Part destination folder_id is not configured.")
    if not _is_non_empty_str(cfg_index) or cfg_index.startswith("YOUR_"):
        return OwnershipCheckResult(False, f"{grade} Part index_file_id is not configured.")

    if entry.get("destination_folder_id") != cfg_folder:
        return OwnershipCheckResult(False, "Entry destination_folder_id does not match configured Grade/Part folder.")
    if entry.get("docx_id") != cfg_index:
        return OwnershipCheckResult(False, "Entry docx_id does not match configured Grade/Part index_file_id.")
    if proof is not None:
        if proof.get("destination_folder_id") != cfg_folder or proof.get("index_file_id") != cfg_index:
            return OwnershipCheckResult(False, "DOCX Undo proof does not match configured Grade/Part index.")

    return OwnershipCheckResult(True, "DOCX target matches configured Grade/Part index.", proof=proof)


def create_drive_action_receipt(
    *,
    entry: dict[str, Any],
    action_status: str,
    issued_at: str,
    secret: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Create a signed Drive action receipt binding an entry's status transition after ownership verification."""
    if action_status not in VALID_DRIVE_ACTION_STATUSES:
        raise ValueError(f"Unsupported Drive action status: {action_status!r}")
    if not verify_entry_ownership_proof(entry, secret=secret).ok:
        return None
    key_bytes, err = _resolve_hmac_secret(secret)
    if key_bytes is None:
        log.warning("Cannot issue Drive action receipt: %s", err)
        return None

    entry_id = entry.get("id")
    file_id = entry.get("video_id")
    operation_id = entry.get("operation_id")
    dest_folder_id = entry.get("destination_folder_id")
    if not all(_is_non_empty_str(v) for v in (entry_id, file_id, operation_id, dest_folder_id, issued_at)):
        raise ValueError("Missing required entry fields for Drive action receipt.")

    receipt: dict[str, Any] = {
        "schema_version": DRIVE_ACTION_RECEIPT_SCHEMA_VERSION,
        "purpose": DRIVE_ACTION_RECEIPT_PURPOSE,
        "entry_id": entry_id,
        "file_id": file_id,
        "operation_id": operation_id,
        "destination_folder_id": dest_folder_id,
        "action_status": action_status,
        "issued_at": issued_at,
    }
    receipt["hmac"] = _compute_hmac_hex(key_bytes, canonical_drive_action_receipt_payload(receipt))
    return receipt


def verify_entry_drive_action_receipt(
    entry: object,
    *,
    secret: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify both ownership proof and signed Drive action receipt stored on an Undo entry."""
    own_check = verify_entry_ownership_proof(entry, secret=secret)
    if not own_check.ok:
        return own_check
    if not isinstance(entry, dict):
        return OwnershipCheckResult(False, "Undo entry is not a valid object.")

    action_status = entry.get("drive_action_status")
    if action_status not in VALID_DRIVE_ACTION_STATUSES:
        return OwnershipCheckResult(False, f"Unrecognized or missing drive_action_status: {action_status!r}.")
    entry_id = entry.get("id")
    if not _is_non_empty_str(entry_id):
        return OwnershipCheckResult(False, "Undo entry has no id for Drive action receipt binding.")

    common = _verify_hmac_proof_common(
        entry.get("drive_action_receipt"),
        expected_schema_version=DRIVE_ACTION_RECEIPT_SCHEMA_VERSION,
        expected_purpose=DRIVE_ACTION_RECEIPT_PURPOSE,
        required_fields=(
            "entry_id",
            "file_id",
            "operation_id",
            "destination_folder_id",
            "action_status",
            "issued_at",
            "hmac",
        ),
        canonical_builder=canonical_drive_action_receipt_payload,
        secret=secret,
        label="Drive action receipt",
    )
    if not common.ok or not common.proof:
        return common
    verified = common.proof

    bindings = (
        (verified["entry_id"] == entry_id, "Drive action receipt entry_id does not match Undo entry."),
        (verified["file_id"] == entry.get("video_id"), "Drive action receipt file_id does not match Undo entry."),
        (verified["operation_id"] == entry.get("operation_id"), "Drive action receipt operation_id does not match Undo entry."),
        (
            verified["destination_folder_id"] == entry.get("destination_folder_id"),
            "Drive action receipt destination_folder_id does not match Undo entry.",
        ),
        (verified["action_status"] == action_status, "Drive action receipt status does not match claimed status."),
    )
    for matches, err_msg in bindings:
        if not matches:
            return OwnershipCheckResult(False, err_msg)
    return common


def _fetch_live_drive_metadata(
    drive,
    file_id: str,
    *,
    fields: str,
) -> tuple[Optional[dict[str, Any]], Optional[DriveRemovalResult]]:
    try:
        metadata = drive.files().get(
            fileId=file_id,
            fields=fields,
            supportsAllDrives=True,
        ).execute()
        return metadata, None
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status == 404:
            return None, DriveRemovalResult(
                outcome=DriveRemovalOutcome.FILE_NOT_FOUND,
                ok=False,
                message="Drive file was not found (404).",
                detail=str(exc),
            )
        return None, DriveRemovalResult(
            outcome=DriveRemovalOutcome.METADATA_UNAVAILABLE,
            ok=False,
            message=f"Could not retrieve live Drive metadata (HTTP {status}); refusing action.",
            detail=str(exc),
        )
    except Exception as exc:
        return None, DriveRemovalResult(
            outcome=DriveRemovalOutcome.METADATA_UNAVAILABLE,
            ok=False,
            message="Could not retrieve live Drive metadata; refusing action.",
            detail=str(exc),
        )


def verify_drive_metadata_matches_proof(metadata: object, proof: dict[str, Any]) -> OwnershipCheckResult:
    """Verify live Google Drive metadata independently matches the signed video ownership proof."""
    if not isinstance(metadata, dict) or not metadata.get("id"):
        return OwnershipCheckResult(False, "Drive returned empty or malformed file metadata.")
    if metadata.get("id") != proof["file_id"]:
        return OwnershipCheckResult(
            False,
            f"Drive file ID {metadata.get('id')!r} does not match signed proof {proof['file_id']!r}.",
        )

    app_props = metadata.get("appProperties")
    if not isinstance(app_props, dict):
        return OwnershipCheckResult(False, "Drive file metadata is missing application ownership appProperties.")
    if app_props.get(OWNERSHIP_MARKER_KEY) != OWNERSHIP_MARKER_VALUE:
        return OwnershipCheckResult(
            False,
            f"Drive file metadata ownership marker {app_props.get(OWNERSHIP_MARKER_KEY)!r} does not match.",
        )
    if app_props.get(OPERATION_ID_KEY) != proof["operation_id"]:
        return OwnershipCheckResult(
            False,
            f"Drive file operation ID {app_props.get(OPERATION_ID_KEY)!r} does not match signed proof.",
        )
    if app_props.get(DESTINATION_FOLDER_KEY) != proof["destination_folder_id"]:
        return OwnershipCheckResult(
            False,
            "Drive file appProperties destination folder ID does not match signed proof.",
        )

    parents = metadata.get("parents")
    if not isinstance(parents, list) or proof["destination_folder_id"] not in parents:
        return OwnershipCheckResult(
            False,
            f"Drive file is not verified inside expected destination folder {proof['destination_folder_id']!r}.",
        )
    return OwnershipCheckResult(True, "Live Drive metadata matches signed ownership proof.", proof=proof)


def verify_live_index_metadata(
    metadata: object,
    *,
    expected_index_file_id: str,
    expected_folder_id: str,
    expected_mime_type: Optional[str] = None,
) -> OwnershipCheckResult:
    """Verify live Drive metadata for the configured binary DOCX or native Google Docs index file."""
    if not isinstance(metadata, dict) or not metadata.get("id"):
        return OwnershipCheckResult(False, "Drive returned empty or malformed index metadata.")
    if metadata.get("id") != expected_index_file_id:
        return OwnershipCheckResult(False, "Drive index ID does not match configured index_file_id.")
    if metadata.get("trashed"):
        return OwnershipCheckResult(False, f"Configured index file {expected_index_file_id} is in the Drive Bin.")
    mime = metadata.get("mimeType")
    allowed = (expected_mime_type,) if expected_mime_type else tuple(SUPPORTED_INDEX_MIMES)
    if mime not in allowed:
        expected_desc = expected_mime_type or "binary DOCX or native Google Docs"
        return OwnershipCheckResult(
            False,
            f"Unsupported recording-index MIME type {mime!r}; expected {expected_desc}.",
        )
    parents = metadata.get("parents")
    if not isinstance(parents, list) or expected_folder_id not in parents:
        return OwnershipCheckResult(
            False,
            f"Configured index file {expected_index_file_id} is not inside configured folder {expected_folder_id!r}.",
        )
    return OwnershipCheckResult(True, "Live index metadata matches configured Grade/Part index.")


def verify_live_docx_metadata(
    metadata: object,
    *,
    expected_index_file_id: str,
    expected_folder_id: str,
) -> OwnershipCheckResult:
    """Verify live Drive metadata specifically expecting a binary DOCX index file."""
    return verify_live_index_metadata(
        metadata,
        expected_index_file_id=expected_index_file_id,
        expected_folder_id=expected_folder_id,
        expected_mime_type=DOCX_MIME,
    )


def _resolve_folder_for_entry(entry: dict[str, Any]) -> Optional[dict[str, Any]]:
    folder_key = entry.get("folder_key")
    if folder_key not in config.FOLDERS:
        grade_raw = str(entry.get("grade", "")).upper().strip()
        folder_key = next(
            (key for key, value in config.FOLDERS.items() if str(value.get("code", "")).upper() == grade_raw),
            None,
        )
    if folder_key not in config.FOLDERS:
        return None
    folder = dict(config.FOLDERS[folder_key])
    if entry.get("destination_folder_id"):
        folder["id"] = entry["destination_folder_id"]
    return folder


def _verify_and_revert_gdoc_index(
    entry: dict[str, Any],
    proof: dict[str, Any],
    *,
    docs: Any,
    before_mutation: Optional[Callable[[], None]],
) -> DocxRevertResult:
    from docx_updater import _resolve_docs_client
    from gdocs_updater import check_gdoc_cell_state_for_undo, revert_google_doc_in_drive

    index_id = proof["index_file_id"]
    dest_folder_id = proof["destination_folder_id"]
    docs_client = _resolve_docs_client(docs, dest_folder_id, folder=_resolve_folder_for_entry(entry))
    if entry.get("index_action_status") == "reverted":
        state, _, _ = check_gdoc_cell_state_for_undo(
            docs_client, index_id, proof["link"], entry["original_cell_snapshot"], entry["post_cell_snapshot"],
            expected_session_num=proof["session_number"], expected_row_label=proof["row_label"],
            expected_row_mode=proof["row_identity_mode"], expected_row_date=proof["row_date_text"],
        )
        if state == "already_reverted":
            return DocxRevertResult(
                outcome=DocxRevertOutcome.NOT_FOUND_IN_DOCX, ok=True,
                message="Google Doc: prior revert confirmed — link already removed.",
            )
        return DocxRevertResult(
            outcome=DocxRevertOutcome.CELL_MODIFIED, ok=False,
            message="Target Google Doc cell does not match reconciled original state.",
        )

    pre_state, _, _ = check_gdoc_cell_state_for_undo(
        docs_client, index_id, proof["link"], entry["original_cell_snapshot"], entry["post_cell_snapshot"],
        expected_session_num=proof["session_number"], expected_row_label=proof["row_label"],
        expected_row_mode=proof["row_identity_mode"], expected_row_date=proof["row_date_text"],
    )
    if pre_state == "cell_modified":
        return DocxRevertResult(
            outcome=DocxRevertOutcome.CELL_MODIFIED, ok=False,
            message="Target Google Doc cell or row identity changed after upload; refusing to overwrite later edits.",
            detail=f"Row {proof['row_label']} no longer matches signed post-upload state.",
        )
    if pre_state == "already_reverted":
        return DocxRevertResult(
            outcome=DocxRevertOutcome.NOT_FOUND_IN_DOCX, ok=True,
            message="Google Doc: the link was already gone — nothing to remove.",
        )
    if before_mutation is not None:
        before_mutation()
    res = revert_google_doc_in_drive(
        docs_client,
        index_id,
        proof["link"],
        entry["original_cell_snapshot"],
        expected_session_num=proof["session_number"],
        expected_row_label=proof["row_label"],
        expected_post_cell_snapshot=entry["post_cell_snapshot"],
        expected_row_mode=proof["row_identity_mode"],
        expected_row_date=proof["row_date_text"],
    )
    if res == "cell_modified":
        return DocxRevertResult(
            outcome=DocxRevertOutcome.CELL_MODIFIED, ok=False,
            message="Target Google Doc cell was modified after upload; refusing to overwrite subsequent edits.",
            detail=f"Row {proof['row_label']} no longer matches signed post-upload cell state.",
        )
    if res == "reverted":
        return DocxRevertResult(outcome=DocxRevertOutcome.REVERTED, ok=True, message="Google Doc link removed.")
    return DocxRevertResult(
        outcome=DocxRevertOutcome.NOT_FOUND_IN_DOCX, ok=True,
        message="Google Doc: the link was already gone — nothing to remove.",
    )


def verify_and_revert_docx_in_drive(
    drive,
    entry: dict[str, Any],
    *,
    secret: Optional[str] = None,
    docs: Any = None,
    before_mutation: Optional[Callable[[], None]] = None,
) -> DocxRevertResult:
    """Verify two-stage proofs, configured Grade/Part index, live metadata, and post-image before reverting."""
    kind, kind_err = resolve_entry_index_kind(entry)
    if kind is None:
        return DocxRevertResult(
            outcome=DocxRevertOutcome.VERIFICATION_FAILED, ok=False,
            message="Index Undo metadata consistency check failed; document was not touched.", detail=kind_err,
        )
    sig_check = verify_entry_index_undo_authorization(entry, secret=secret)
    if not sig_check.ok or not sig_check.proof:
        return DocxRevertResult(
            outcome=DocxRevertOutcome.VERIFICATION_FAILED,
            ok=False,
            message="Index Undo cryptographic verification failed; Drive document was not touched.",
            detail=sig_check.reason,
        )
    proof = sig_check.proof

    cfg_check = verify_configured_docx_target(entry, proof)
    if not cfg_check.ok:
        return DocxRevertResult(
            outcome=DocxRevertOutcome.VERIFICATION_FAILED,
            ok=False,
            message="Index Undo configured Grade/Part verification failed; Drive document was not touched.",
            detail=cfg_check.reason,
        )

    index_id = proof["index_file_id"]
    dest_folder_id = proof["destination_folder_id"]
    metadata, fetch_err = _fetch_live_drive_metadata(drive, index_id, fields=DRIVE_DOCX_METADATA_FIELDS)
    if fetch_err is not None:
        outcome = (
            DocxRevertOutcome.FILE_NOT_FOUND
            if fetch_err.outcome == DriveRemovalOutcome.FILE_NOT_FOUND
            else DocxRevertOutcome.METADATA_UNAVAILABLE
        )
        return DocxRevertResult(outcome=outcome, ok=False, message=fetch_err.message, detail=fetch_err.detail)

    expected_mime = GOOGLE_DOC_MIME if kind == "google_doc" else DOCX_MIME
    meta_check = verify_live_index_metadata(
        metadata,
        expected_index_file_id=index_id,
        expected_folder_id=dest_folder_id,
        expected_mime_type=expected_mime,
    )
    if not meta_check.ok:
        return DocxRevertResult(
            outcome=DocxRevertOutcome.VERIFICATION_FAILED,
            ok=False,
            message="Live Drive index metadata verification failed; document was not touched.",
            detail=meta_check.reason,
        )

    if kind == "google_doc":
        try:
            return _verify_and_revert_gdoc_index(entry, proof, docs=docs, before_mutation=before_mutation)
        except Exception as exc:
            return DocxRevertResult(
                outcome=DocxRevertOutcome.REVERT_ERROR,
                ok=False,
                message=f"Google Docs revert failed: {exc}",
                detail=str(exc),
            )

    try:
        from docx_updater import revert_docx_in_drive

        if before_mutation is not None:
            before_mutation()
        res = revert_docx_in_drive(
            drive,
            index_id,
            proof["link"],
            entry["original_cell_xml"],
            expected_session_num=proof["session_number"],
            expected_row_label=proof["row_label"],
            expected_post_cell_xml=entry["post_cell_xml"],
            expected_row_mode=proof["row_identity_mode"],
            expected_row_date=proof["row_date_text"],
        )
    except Exception as exc:
        return DocxRevertResult(
            outcome=DocxRevertOutcome.REVERT_ERROR,
            ok=False,
            message=f"Docx revert failed: {exc}",
            detail=str(exc),
        )

    if res == "cell_modified":
        return DocxRevertResult(
            outcome=DocxRevertOutcome.CELL_MODIFIED,
            ok=False,
            message="Target DOCX cell was modified after upload; refusing to overwrite subsequent edits.",
            detail=f"Row {proof['row_label']} no longer matches signed post-upload cell state.",
        )
    if res == "reverted":
        return DocxRevertResult(outcome=DocxRevertOutcome.REVERTED, ok=True, message="Docx link removed.")
    return DocxRevertResult(
        outcome=DocxRevertOutcome.NOT_FOUND_IN_DOCX,
        ok=True,
        message="Docx: the link was already gone — nothing to remove.",
    )


def verify_reconciled_drive_action(
    drive,
    entry: dict[str, Any],
    *,
    secret: Optional[str] = None,
) -> DriveRemovalResult:
    """Verify cryptographic receipt, ownership proof, and live Drive state before reconciling terminal status."""
    sig_check = verify_entry_ownership_proof(entry, secret=secret)
    if not sig_check.ok or not sig_check.proof:
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED,
            ok=False,
            message="Ownership verification failed during reconciliation; local state preserved.",
            detail=sig_check.reason,
        )

    receipt_check = verify_entry_drive_action_receipt(entry, secret=secret)
    if not receipt_check.ok:
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED,
            ok=False,
            message="Drive action receipt verification failed; imported or unauthenticated status rejected.",
            detail=receipt_check.reason,
        )

    claimed_status = entry.get("drive_action_status")
    if claimed_status not in ("trashed", "permanently_deleted"):
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED,
            ok=False,
            message=f"Unsupported terminal Drive status {claimed_status!r} for reconciliation.",
        )

    proof = sig_check.proof
    metadata, fetch_err = _fetch_live_drive_metadata(drive, proof["file_id"], fields=DRIVE_FILE_METADATA_FIELDS)

    if claimed_status == "trashed":
        if fetch_err is not None:
            return fetch_err
        meta_check = verify_drive_metadata_matches_proof(metadata, proof)
        if not meta_check.ok:
            return DriveRemovalResult(
                outcome=DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED,
                ok=False,
                message="Live Drive ownership verification failed during trash reconciliation.",
                detail=meta_check.reason,
            )
        if metadata.get("trashed") is not True:
            return DriveRemovalResult(
                outcome=DriveRemovalOutcome.TRASH_REJECTED,
                ok=False,
                message="Live Drive file is not in the Drive Bin; refusing unverified trashed reconciliation.",
            )
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.ALREADY_TRASHED,
            ok=True,
            message="Verified signed trash receipt and live Drive Bin state.",
        )

    # claimed_status == "permanently_deleted"
    if fetch_err is not None:
        if fetch_err.outcome == DriveRemovalOutcome.FILE_NOT_FOUND:
            return DriveRemovalResult(
                outcome=DriveRemovalOutcome.PERMANENTLY_DELETED,
                ok=True,
                message="Verified signed permanent-delete receipt and confirmed file absence (404).",
            )
        return fetch_err

    return DriveRemovalResult(
        outcome=DriveRemovalOutcome.DELETE_REJECTED,
        ok=False,
        message="Drive file still exists in Drive; refusing permanently_deleted reconciliation.",
    )


def verify_and_remove_drive_video(
    drive,
    entry: dict[str, Any],
    *,
    permanent: bool,
    secret: Optional[str] = None,
    before_mutation: Optional[Callable[[], None]] = None,
) -> DriveRemovalResult:
    """Verify cryptographic proof + live Drive metadata before trashing or permanently deleting a Drive file."""
    sig_check = verify_entry_ownership_proof(entry, secret=secret)
    if not sig_check.ok or not sig_check.proof:
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED,
            ok=False,
            message="Ownership verification failed; Drive file was not touched.",
            detail=sig_check.reason,
        )
    proof = sig_check.proof
    file_id = proof["file_id"]

    if permanent and not config.is_permanent_undo_delete_enabled():
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.DELETE_REJECTED,
            ok=False,
            message="Permanent deletion is disabled because the explicit confirmation gate is not enabled.",
            detail="UNDO_DELETE_PERMANENTLY and confirmation phrase are required for permanent deletion.",
        )

    metadata, fetch_err = _fetch_live_drive_metadata(drive, file_id, fields=DRIVE_FILE_METADATA_FIELDS)
    if fetch_err is not None:
        return fetch_err

    meta_check = verify_drive_metadata_matches_proof(metadata, proof)
    if not meta_check.ok:
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED,
            ok=False,
            message="Live Drive ownership verification failed; Drive file was not touched.",
            detail=meta_check.reason,
        )

    if not permanent and metadata.get("trashed") is True:
        return DriveRemovalResult(
            outcome=DriveRemovalOutcome.ALREADY_TRASHED,
            ok=True,
            message="Video is already in the Drive Bin.",
        )

    if before_mutation is not None:
        try:
            before_mutation()
        except Exception as exc:
            return DriveRemovalResult(
                outcome=DriveRemovalOutcome.DELETE_REJECTED if permanent else DriveRemovalOutcome.TRASH_REJECTED,
                ok=False,
                message=f"Could not persist Undo intent locally before calling Drive: {exc}",
                detail=str(exc),
            )

    return _execute_drive_mutation(drive, file_id, permanent=permanent)


def _execute_drive_mutation(drive, file_id: str, *, permanent: bool) -> DriveRemovalResult:
    action_label = "permanent deletion" if permanent else "trash"
    success_outcome = DriveRemovalOutcome.PERMANENTLY_DELETED if permanent else DriveRemovalOutcome.TRASHED
    rejected_outcome = DriveRemovalOutcome.DELETE_REJECTED if permanent else DriveRemovalOutcome.TRASH_REJECTED
    success_msg = (
        "Drive confirmed permanent deletion."
        if permanent
        else "Drive confirmed moving the video to the Bin."
    )
    ambiguous_prefix = "Permanent deletion request" if permanent else "Drive trash request"
    try:
        if permanent:
            drive.files().delete(fileId=file_id, supportsAllDrives=True).execute()
        else:
            drive.files().update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True).execute()
        return DriveRemovalResult(outcome=success_outcome, ok=True, message=success_msg)
    except HttpError as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status == 404:
            return DriveRemovalResult(
                outcome=DriveRemovalOutcome.FILE_NOT_FOUND,
                ok=False,
                message=f"Drive file was not found during {action_label} request (404).",
                detail=str(exc),
            )
        return DriveRemovalResult(
            outcome=rejected_outcome,
            ok=False,
            message=f"Drive rejected the {action_label} request (HTTP {status}).",
            detail=str(exc),
        )
    except Exception as exc:
        return DriveRemovalResult(
            outcome=rejected_outcome,
            ok=False,
            message=(
                f"{ambiguous_prefix} did not confirm ({exc}); Drive may already have accepted it. "
                "Tap Undo again to verify Drive metadata and reconcile safely."
            ),
            detail=str(exc),
        )
