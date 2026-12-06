"""Offline regression tests for cryptographic and live-Drive Undo ownership verification."""
from __future__ import annotations

import io
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
import drive_api
import health_check
import undo_admin
import undo_ownership
import upload_lifecycle
from models import Recording
from state import StateStore
from undo_ownership import (
    DESTINATION_FOLDER_KEY,
    OPERATION_ID_KEY,
    OWNERSHIP_MARKER_KEY,
    OWNERSHIP_MARKER_VALUE,
    DOCX_MIME,
    DocxRevertOutcome,
    DriveRemovalOutcome,
    build_drive_app_properties,
    create_docx_completion_receipt,
    create_docx_undo_proof,
    create_drive_action_receipt,
    create_ownership_proof,
    verify_and_remove_drive_video,
    verify_and_revert_docx_in_drive,
    verify_configured_docx_target,
    verify_entry_docx_completion_receipt,
    verify_entry_docx_undo_authorization,
    verify_entry_docx_undo_proof,
    verify_entry_drive_action_receipt,
    verify_entry_ownership_proof,
    verify_reconciled_drive_action,
)
from undo_store import UndoStore
from utils import build_drive_filename


def _http_error(status: int, reason: str = "error") -> HttpError:
    resp = types.SimpleNamespace(status=status, reason=reason)
    return HttpError(resp, json.dumps({"error": {"message": reason}}).encode("utf-8"))


class _FakeReq:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, **_kwargs):
        return self._fn()


class FakeDrive:
    def __init__(self, metadata_by_id: dict[str, dict] | None = None, *, get_error=None, update_error=None, delete_error=None):
        self.metadata_by_id = metadata_by_id or {}
        self.get_error = get_error
        self.update_error = update_error
        self.delete_error = delete_error
        self.get_calls: list[dict] = []
        self.update_calls: list[dict] = []
        self.delete_calls: list[dict] = []

    def files(self):
        return self

    def list(self, **_kwargs):
        return _FakeReq(lambda: {"files": [
            dict(meta) for meta in self.metadata_by_id.values() if not meta.get("trashed")
        ]})

    def get(self, fileId, **kwargs):
        self.get_calls.append({"fileId": fileId, **kwargs})

        def _exec():
            if self.get_error is not None:
                raise self.get_error
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            return dict(self.metadata_by_id[fileId])

        return _FakeReq(_exec)

    def update(self, fileId, body=None, **kwargs):
        self.update_calls.append({"fileId": fileId, "body": body, **kwargs})

        def _exec():
            if self.update_error is not None:
                raise self.update_error
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            if isinstance(body, dict) and "trashed" in body:
                self.metadata_by_id[fileId]["trashed"] = body["trashed"]
            return dict(self.metadata_by_id[fileId])

        return _FakeReq(_exec)

    def delete(self, fileId, **kwargs):
        self.delete_calls.append({"fileId": fileId, **kwargs})

        def _exec():
            if self.delete_error is not None:
                raise self.delete_error
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            self.metadata_by_id.pop(fileId, None)
            return {}

        return _FakeReq(_exec)


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.edited: list[tuple[int, str]] = []

    def send_message(self, text: str, reply_markup=None) -> int:
        self.sent.append((text, reply_markup))
        return len(self.sent)

    def edit_message(self, message_id: int, text: str) -> None:
        self.edited.append((message_id, text))


@pytest.fixture()
def undo_env(tmp_path: Path, monkeypatch):
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    monkeypatch.setattr(config, "UNDO_FILE", undo_path)
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "4f8a21c903d75b62e819a04c3f7e2d519a8c604b2f1e3d7c5a9b8071625344ef")
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY", False)
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY_REQUESTED", False)
    monkeypatch.setattr(config, "UNDO_PERMANENT_DELETE_CONFIRM", "")
    return state_path, undo_path


def _signed_entry_and_drive(
    *,
    file_id: str = "DRV_FILE_1",
    op_id: str = "op-abc-123",
    dest_folder_id: str = "g10-p1",
    created_at: str = "2026-12-05T12:00:00+00:00",
    extra_entry: dict | None = None,
    extra_meta: dict | None = None,
) -> tuple[dict, FakeDrive]:
    proof = create_ownership_proof(
        file_id=file_id,
        operation_id=op_id,
        destination_folder_id=dest_folder_id,
        created_at=created_at,
    )
    assert proof is not None
    entry = {
        "rec_key": "rec-1",
        "state_destination": "G10:P1",
        "topic": "G10 Algebra",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "destination_folder_id": dest_folder_id,
        "session": 1,
        "video_name": "GMT20261205_G10_S1.mp4",
        "video_id": file_id,
        "video_uploaded": True,
        "video_owned": True,
        "ownership": "created_by_this_operation",
        "operation_id": op_id,
        "ownership_proof": proof,
        "docx_updated": False,
    }
    if extra_entry:
        entry.update(extra_entry)
    meta = {
        "id": file_id,
        "name": "GMT20261205_G10_S1.mp4",
        "trashed": False,
        "parents": [dest_folder_id],
        "appProperties": build_drive_app_properties(op_id, dest_folder_id),
        "createdTime": created_at,
    }
    if extra_meta:
        meta.update(extra_meta)
    return entry, FakeDrive({file_id: meta})


def test_video_owned_true_without_signature_is_rejected(undo_env):
    state_path, undo_path = undo_env
    StateStore(state_path).mark("rec-1", "uploaded")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "victim.mp4",
        "video_id": "VICTIM_ID",
        "video_owned": True,
        "docx_updated": False,
    })
    drive = FakeDrive({"VICTIM_ID": {"id": "VICTIM_ID", "trashed": False, "parents": ["g10-p1"]}})
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert "Ownership verification failed" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["undone"] is False


def test_ownership_string_claim_without_signature_is_rejected(undo_env):
    state_path, undo_path = undo_env
    StateStore(state_path).mark("rec-1", "uploaded")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "victim.mp4",
        "video_id": "VICTIM_ID",
        "ownership": "created_by_this_operation",
        "docx_updated": False,
    })
    drive = FakeDrive({"VICTIM_ID": {"id": "VICTIM_ID", "trashed": False, "parents": ["g10-p1"]}})
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert "Ownership verification failed" in bot.sent[-1][0]


def test_valid_signature_with_altered_file_id_is_rejected(undo_env):
    state_path, undo_path = undo_env
    entry, drive = _signed_entry_and_drive(file_id="REAL_ID")
    # Case 1: Entry video_id altered while proof keeps REAL_ID
    tampered_outer = dict(entry, video_id="OTHER_ID")
    drive.metadata_by_id["OTHER_ID"] = dict(drive.metadata_by_id["REAL_ID"], id="OTHER_ID")
    assert verify_and_remove_drive_video(drive, tampered_outer, permanent=False).outcome == (
        DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    )
    # Case 2: Both entry video_id and proof file_id altered without re-signing
    tampered_proof = dict(entry["ownership_proof"], file_id="OTHER_ID")
    tampered_both = dict(entry, video_id="OTHER_ID", ownership_proof=tampered_proof)
    assert verify_and_remove_drive_video(drive, tampered_both, permanent=False).outcome == (
        DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    )
    assert drive.update_calls == []
    assert drive.delete_calls == []


def test_valid_signature_with_altered_operation_id_is_rejected(undo_env):
    entry, drive = _signed_entry_and_drive(op_id="op-real")
    tampered_outer = dict(entry, operation_id="op-forged")
    assert verify_entry_ownership_proof(tampered_outer).ok is False
    tampered_proof = dict(entry["ownership_proof"], operation_id="op-forged")
    tampered_both = dict(entry, operation_id="op-forged", ownership_proof=tampered_proof)
    assert verify_and_remove_drive_video(drive, tampered_both, permanent=False).outcome == (
        DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    )
    assert drive.update_calls == []


def test_valid_signature_with_altered_destination_is_rejected(undo_env):
    entry, drive = _signed_entry_and_drive(dest_folder_id="g10-p1")
    tampered_outer = dict(entry, destination_folder_id="g10-p2")
    assert verify_entry_ownership_proof(tampered_outer).ok is False
    tampered_proof = dict(entry["ownership_proof"], destination_folder_id="g10-p2")
    tampered_both = dict(entry, destination_folder_id="g10-p2", ownership_proof=tampered_proof)
    assert verify_and_remove_drive_video(drive, tampered_both, permanent=False).outcome == (
        DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    )
    # Also test valid signature when live Drive file parents do not contain destination folder
    drive.metadata_by_id["DRV_FILE_1"]["parents"] = ["wrong-folder"]
    assert verify_and_remove_drive_video(drive, entry, permanent=False).outcome == (
        DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    )
    assert drive.update_calls == []


def test_valid_signature_but_drive_metadata_marker_missing_is_rejected(undo_env):
    entry, drive = _signed_entry_and_drive(extra_meta={"appProperties": {}})
    res = verify_and_remove_drive_video(drive, entry, permanent=False)
    assert res.ok is False
    assert res.outcome == DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    assert drive.update_calls == []
    assert drive.delete_calls == []


def test_valid_signature_but_drive_operation_id_differs_is_rejected(undo_env):
    entry, drive = _signed_entry_and_drive(
        op_id="op-expected",
        extra_meta={"appProperties": build_drive_app_properties("op-different", "g10-p1")},
    )
    res = verify_and_remove_drive_video(drive, entry, permanent=False)
    assert res.ok is False
    assert res.outcome == DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    assert drive.update_calls == []


def test_existing_reused_file_is_rejected_for_destructive_undo(undo_env):
    state_path, undo_path = undo_env
    rec = Recording(
        meeting_id="m1",
        meeting_uuid="u1",
        topic="G10 Algebra",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id="REC_EXIST",
        file_size=8,
        download_url="https://zoom.invalid/dl",
        recording_type="shared_screen_with_speaker_view",
    )
    fname = build_drive_filename(rec, "G10", 1)
    drive = FakeDrive({
        "PREEXISTING": {
            "id": "PREEXISTING",
            "name": fname,
            "size": "8",
            "webViewLink": "https://drive.google.com/file/d/PREEXISTING/view",
            "trashed": False,
            "parents": ["g10-p1"],
        }
    })
    with patch.object(drive_api, "find_file", return_value=drive.metadata_by_id["PREEXISTING"]):
        upload_res = drive_api.upload_recording(drive, object(), rec, {"id": "g10-p1", "code": "G10"}, 1)
    assert upload_res["existing"] is True
    assert upload_res["created"] is False
    assert upload_res["ownership_proof"] is None

    # Even if an Undo record points to that reused file (with or without video_owned), Undo must not trash it.
    entry_id = UndoStore(undo_path).add({
        "rec_key": "REC_EXIST",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": fname,
        "video_id": "PREEXISTING",
        "video_owned": False,
        "ownership": "pre_existing",
        "docx_updated": False,
    })
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.update_calls == []
    assert drive.delete_calls == []


def test_target_metadata_unavailable_rejects_without_destructive_request(undo_env):
    entry, _ = _signed_entry_and_drive()
    failing_drive = FakeDrive(get_error=_http_error(500, "backendError"))
    res = verify_and_remove_drive_video(failing_drive, entry, permanent=False)
    assert res.ok is False
    assert res.outcome == DriveRemovalOutcome.METADATA_UNAVAILABLE
    assert failing_drive.update_calls == []
    assert failing_drive.delete_calls == []

    timeout_drive = FakeDrive(get_error=TimeoutError("Drive timed out"))
    res2 = verify_and_remove_drive_video(timeout_drive, entry, permanent=False)
    assert res2.ok is False
    assert res2.outcome == DriveRemovalOutcome.METADATA_UNAVAILABLE
    assert timeout_drive.update_calls == []


def test_drive_file_not_found_distinguished_from_verification_failure(undo_env):
    entry, _ = _signed_entry_and_drive(file_id="MISSING_FILE")
    empty_drive = FakeDrive({})
    res = verify_and_remove_drive_video(empty_drive, entry, permanent=False)
    assert res.ok is False
    assert res.outcome == DriveRemovalOutcome.FILE_NOT_FOUND
    assert empty_drive.update_calls == []
    assert empty_drive.delete_calls == []


def test_missing_hmac_secret_fails_closed_everywhere(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    entry, drive = _signed_entry_and_drive()
    entry_id = UndoStore(undo_path).add(entry)

    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "")
    res = verify_and_remove_drive_video(drive, entry, permanent=False)
    assert res.ok is False
    assert res.outcome == DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    assert drive.get_calls == []
    assert drive.update_calls == []
    assert drive.delete_calls == []

    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert "Ownership verification failed" in bot.sent[-1][0]

    ok, _ = health_check.check_undo_ownership_secret()
    assert ok is False


def test_old_unsigned_undo_record_is_displayable_and_non_destructive(undo_env):
    state_path, undo_path = undo_env
    StateStore(state_path).mark("rec-legacy", "uploaded")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-legacy",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "session": 3,
        "video_name": "GMT20260901_G10_S3.mp4",
        "video_id": "LEGACY_VID",
        "video_owned": True,  # legacy untrusted claim
        "docx_updated": False,
    })
    bot = _FakeBot()
    undo_admin._handle_undo_list(bot)
    assert entry_id in json.dumps(bot.sent[-1][1])

    undo_admin._handle_undo_ask(bot, entry_id)
    ask_text = bot.sent[-1][0]
    assert "untouched" in ask_text.lower()
    assert "no verifiable cryptographic ownership proof" in ask_text.lower()

    drive = FakeDrive({"LEGACY_VID": {"id": "LEGACY_VID", "trashed": False, "parents": ["g10-p1"]}})
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert UndoStore(undo_path).get(entry_id)["undone"] is False


def test_valid_proof_and_matching_drive_metadata_permits_trash(undo_env):
    state_path, undo_path = undo_env
    StateStore(state_path).mark_destination("rec-1", "G10:P1", "verified", drive_file_id="DRV_FILE_1")
    entry, drive = _signed_entry_and_drive()
    entry_id = UndoStore(undo_path).add(entry)
    bot = _FakeBot()

    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert len(drive.get_calls) == 1
    assert len(drive.update_calls) == 1
    assert drive.update_calls[0]["body"] == {"trashed": True}
    assert drive.delete_calls == []
    assert "Drive Bin" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert UndoStore(undo_path).get(entry_id)["drive_action_status"] == "trashed"
    assert StateStore(state_path).get_destination("rec-1", "G10:P1") is None


def test_permanent_deletion_requires_both_valid_proof_and_permanent_gate(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    entry, drive = _signed_entry_and_drive()

    # 1. Valid proof, but permanent gate disabled (or requested without confirmation phrase) -> blocked
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY_REQUESTED", True)
    monkeypatch.setattr(config, "UNDO_PERMANENT_DELETE_CONFIRM", "")
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY", False)
    res_blocked = verify_and_remove_drive_video(drive, entry, permanent=True)
    assert res_blocked.ok is False
    assert res_blocked.outcome == DriveRemovalOutcome.DELETE_REJECTED
    assert drive.delete_calls == []

    # 2. Permanent gate enabled, but entry has NO valid proof -> still blocked!
    monkeypatch.setattr(config, "UNDO_PERMANENT_DELETE_CONFIRM", "I_UNDERSTAND_PERMANENT_DELETE")
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY", True)
    forged = dict(entry, ownership_proof=None, video_owned=True, ownership="created_by_this_operation")
    res_forged = verify_and_remove_drive_video(drive, forged, permanent=True)
    assert res_forged.ok is False
    assert res_forged.outcome == DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED
    assert drive.delete_calls == []

    # 3. Both valid proof + matching Drive metadata + permanent gate enabled -> delete permitted
    entry_id = UndoStore(undo_path).add(entry)
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.update_calls == []
    assert len(drive.delete_calls) == 1
    assert "Permanently deleted" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["drive_action_status"] == "permanently_deleted"


def test_drive_trash_rejection_produces_no_false_success(undo_env):
    state_path, undo_path = undo_env
    StateStore(state_path).mark_destination("rec-1", "G10:P1", "verified", drive_file_id="DRV_FILE_1")
    entry, _ = _signed_entry_and_drive()
    entry_id = UndoStore(undo_path).add(entry)
    failing_drive = FakeDrive(
        {
            "DRV_FILE_1": {
                "id": "DRV_FILE_1",
                "trashed": False,
                "parents": ["g10-p1"],
                "appProperties": build_drive_app_properties("op-abc-123", "g10-p1"),
            }
        },
        update_error=_http_error(403, "insufficientFilePermissions"),
    )
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=failing_drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    msg = bot.sent[-1][0]
    assert "Drive rejected the trash request" in msg
    assert "Moved" not in msg
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert StateStore(state_path).get_destination("rec-1", "G10:P1")["status"] == "verified"


def test_drive_succeeds_but_local_state_write_fails_reconciles_idempotently(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    StateStore(state_path).mark_destination("rec-1", "G10:P1", "verified", drive_file_id="DRV_FILE_1")
    entry, drive = _signed_entry_and_drive()
    entry_id = UndoStore(undo_path).add(entry)
    bot = _FakeBot()

    # First attempt: Drive trash succeeds, then UndoStore.mark_undone fails to persist!
    with patch.object(undo_admin, "get_drive_service", return_value=drive), \
         patch.object(UndoStore, "mark_undone", side_effect=OSError("disk I/O error")):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert len(drive.update_calls) == 1
    assert drive.metadata_by_id["DRV_FILE_1"]["trashed"] is True
    first_msg = bot.sent[-1][0]
    assert "Reconciliation required" in first_msg
    assert "Drive already confirmed" in first_msg
    # Note: drive_action_status="trashed" was persisted even though mark_undone failed.
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert UndoStore(undo_path).get(entry_id)["drive_action_status"] == "trashed"

    # Retry Undo: must reconcile local state WITHOUT sending a second trash request!
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert len(drive.update_calls) == 1  # NO duplicate trash call!
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert StateStore(state_path).get_destination("rec-1", "G10:P1") is None


def test_drive_delete_succeeds_while_post_drive_undo_writes_fail_reconciles_without_repeat_delete(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY", True)
    StateStore(state_path).mark_destination("rec-1", "G10:P1", "verified", drive_file_id="DRV_FILE_1")
    entry, drive = _signed_entry_and_drive()
    entry_id = UndoStore(undo_path).add(entry)
    bot = _FakeBot()

    # Simulate BOTH mark_drive_action_completed and mark_undone failing after Drive delete succeeded,
    # leaving only pre-Drive drive_action_status="pending_delete" on disk.
    with patch.object(undo_admin, "get_drive_service", return_value=drive), \
         patch.object(UndoStore, "mark_drive_action_completed", side_effect=OSError("disk error")), \
         patch.object(UndoStore, "mark_undone", side_effect=OSError("disk error")):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert len(drive.delete_calls) == 1
    assert "DRV_FILE_1" not in drive.metadata_by_id
    assert "Reconciliation required" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["drive_action_status"] == "pending_delete"

    # Retry: Drive returns 404 on metadata fetch, reconciliation sees pending_delete + valid HMAC,
    # completes local cleanup with ZERO duplicate delete calls!
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert len(drive.delete_calls) == 1
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert UndoStore(undo_path).get(entry_id)["drive_action_status"] == "permanently_deleted"
    assert StateStore(state_path).get_destination("rec-1", "G10:P1") is None


def test_full_upload_to_undo_ownership_flow_with_fake_resumable_drive(undo_env):
    state_path, undo_path = undo_env
    rec = Recording(
        meeting_id="m-full",
        meeting_uuid="u-full",
        topic="G10 Physics",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc),
        duration_min=50,
        file_id="ZOOM_FULL_1",
        file_size=8,
        download_url="https://zoom.invalid/full",
        recording_type="shared_screen_with_speaker_view",
    )
    fname = build_drive_filename(rec, "G10", 1)
    drive = FakeDrive({})

    class FakeZoom:
        def open_download(self, _url, start=0):
            return types.SimpleNamespace(raw=io.BytesIO(b"12345678"[start:]), close=lambda: None)

    class FakeCreds:
        valid = True
        expired = False
        token = "tok"
        refresh_token = "ref"

        def to_json(self):
            return "{}"

    def fake_post(url, headers=None, json=None, timeout=None):
        # Record the exact appProperties written at Drive creation time!
        drive.metadata_by_id["CREATED_VID"] = {
            "id": "CREATED_VID",
            "name": json["name"],
            "size": "8",
            "webViewLink": "https://drive.google.com/file/d/CREATED_VID/view",
            "trashed": False,
            "parents": list(json["parents"]),
            "appProperties": dict(json["appProperties"]),
            "createdTime": "2026-12-05T11:01:00+00:00",
        }
        return types.SimpleNamespace(status_code=200, headers={"Location": "https://upload.invalid/s1"}, text="")

    def fake_put(url, headers=None, data=None, timeout=None):
        return types.SimpleNamespace(
            status_code=200,
            headers={},
            json=lambda: {"id": "CREATED_VID"},
            text="",
        )

    bot = _FakeBot()
    grade_folder = {"name": "IGCSE", "code": "G10", "token_file": undo_path.parent / "tok.json"}
    part_folder = {"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"}
    dest = {
        "grade": "G10",
        "part_number": 1,
        "session_number": 1,
        "within_part_session": 1,
        "folder_id": "g10-p1",
        "index_file_id": "g10-i1",
        "destination_key": "G10:P1",
    }
    state = StateStore(state_path)
    undo = UndoStore(undo_path)

    with patch.object(drive_api, "_load_google_credentials", return_value=FakeCreds()), \
         patch.object(drive_api.requests, "post", side_effect=fake_post), \
         patch.object(drive_api.requests, "put", side_effect=fake_put), \
         patch.object(upload_lifecycle, "update_docx_in_drive", return_value={"status": "already_linked", "file_id": "g10-i1"}):
        ok = upload_lifecycle.complete_destination(
            bot=bot,
            drive=drive,
            zoom=FakeZoom(),
            rec=rec,
            grade_folder=grade_folder,
            folder=part_folder,
            destination=dest,
            session_num=1,
            filename=fname,
            state_store=state,
            undo=undo,
        )
    assert ok is True
    entries = undo.recent()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["ownership_proof"]["file_id"] == "CREATED_VID"
    assert drive.metadata_by_id["CREATED_VID"]["appProperties"][OWNERSHIP_MARKER_KEY] == OWNERSHIP_MARKER_VALUE
    assert drive.metadata_by_id["CREATED_VID"]["appProperties"][OPERATION_ID_KEY] == entry["operation_id"]
    assert drive.metadata_by_id["CREATED_VID"]["appProperties"][DESTINATION_FOLDER_KEY] == "g10-p1"

    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry["id"])
    assert len(drive.update_calls) == 1
    assert drive.metadata_by_id["CREATED_VID"]["trashed"] is True
    assert UndoStore(undo_path).get(entry["id"])["undone"] is True


def test_docx_undo_proof_binding_and_tamper_detection(undo_env, monkeypatch):
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )
    xml = ['<w:p><w:r><w:t>Link</w:t></w:r></w:p>']
    post_xml = ['<w:p><w:hyperlink r:id="rId1"><w:r><w:t>Link</w:t></w:r></w:hyperlink></w:p>']
    proof = create_docx_undo_proof(
        index_file_id="g10-i1",
        destination_folder_id="g10-p1",
        operation_id="op-docx-1",
        session_number=1,
        row_label="table 1, row 2",
        link="https://drive.google.com/file/d/VID1/view",
        original_cell_xml=xml,
        created_at="2026-12-06T01:00:00+00:00",
    )
    receipt = create_docx_completion_receipt(
        index_file_id="g10-i1",
        destination_folder_id="g10-p1",
        operation_id="op-docx-1",
        session_number=1,
        row_label="table 1, row 2",
        link="https://drive.google.com/file/d/VID1/view",
        original_cell_xml=xml,
        post_cell_xml=post_xml,
        created_at="2026-12-06T01:01:00+00:00",
    )
    assert proof is not None and receipt is not None
    entry = {
        "id": "u-docx-1",
        "rec_key": "rec-docx-1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "session": 1,
        "destination_folder_id": "g10-p1",
        "operation_id": "op-docx-1",
        "link": "https://drive.google.com/file/d/VID1/view",
        "docx_updated": True,
        "docx_id": "g10-i1",
        "docx_name": "G10_Part1.docx",
        "docx_row_label": "table 1, row 2",
        "original_cell_xml": list(xml),
        "post_cell_xml": list(post_xml),
        "docx_undo_proof": proof,
        "docx_completion_receipt": receipt,
    }
    assert verify_entry_docx_undo_proof(entry).ok is True
    assert verify_entry_docx_completion_receipt(entry).ok is True
    assert verify_entry_docx_undo_authorization(entry).ok is True
    assert verify_configured_docx_target(entry, proof).ok is True

    # Tampered fields or XML hash mismatch must fail verification
    assert verify_entry_docx_undo_authorization(dict(entry, docx_id="EVIL_DOCX")).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, destination_folder_id="evil-folder")).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, link="https://evil.invalid/v")).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, docx_row_label="table 1, row 9")).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, session=2)).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, original_cell_xml=["<w:p><w:r><w:t>EVIL</w:t></w:r></w:p>"])).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, post_cell_xml=["<w:p><w:r><w:t>TAMPER</w:t></w:r></w:p>"])).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, original_cell_xml=[])).ok is False
    assert verify_entry_docx_undo_authorization(dict(entry, docx_completion_receipt=None)).ok is False

    # Valid proof pointing to wrong Grade/Part index must fail configured-target check before touching Drive
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "OTHER_CONFIGURED_DOCX"}}},
    )
    assert verify_configured_docx_target(entry, proof).ok is False
    drive = FakeDrive({
        "g10-i1": {"id": "g10-i1", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": False}
    })
    res_cfg = verify_and_revert_docx_in_drive(drive, entry)
    assert res_cfg.ok is False and res_cfg.outcome == DocxRevertOutcome.VERIFICATION_FAILED
    assert drive.get_calls == []
    assert drive.update_calls == []

    # Configured target restored, but live Drive metadata wrong MIME / wrong folder / trashed -> blocked!
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )
    for bad_meta in (
        {"id": "g10-i1", "mimeType": "application/vnd.google-apps.document", "parents": ["g10-p1"], "trashed": False},
        {"id": "g10-i1", "mimeType": DOCX_MIME, "parents": ["wrong-parent"], "trashed": False},
        {"id": "g10-i1", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": True},
    ):
        bad_drive = FakeDrive({"g10-i1": bad_meta})
        res_meta = verify_and_revert_docx_in_drive(bad_drive, entry)
        assert res_meta.ok is False and res_meta.outcome == DocxRevertOutcome.VERIFICATION_FAILED
        assert bad_drive.update_calls == []


def test_incomplete_docx_snapshot_without_completion_receipt_is_rejected(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )
    xml = ['<w:p><w:r><w:t>Link</w:t></w:r></w:p>']
    snap_only = create_docx_undo_proof(
        index_file_id="g10-i1",
        destination_folder_id="g10-p1",
        operation_id="op-incomplete-1",
        session_number=1,
        row_label="table 1, row 2",
        link="https://drive.google.com/file/d/VID1/view",
        original_cell_xml=xml,
        created_at="2026-12-06T01:00:00+00:00",
    )
    StateStore(state_path).mark_destination("rec-inc", "G10:P1", "index_pending", drive_file_id="VID1")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-inc",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "GMT20261205_G10_S1.mp4",
        "video_id": "VID1",
        "video_owned": False,
        "ownership": "pre_existing",
        "operation_id": "op-incomplete-1",
        "link": "https://drive.google.com/file/d/VID1/view",
        "docx_updated": True,
        "docx_id": "g10-i1",
        "docx_name": "G10_Part1.docx",
        "docx_row_label": "table 1, row 2",
        "original_cell_xml": xml,
        "docx_undo_proof": snap_only,
    })
    drive = FakeDrive({
        "g10-i1": {"id": "g10-i1", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": False}
    })
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert drive.get_calls == []
    assert drive.update_calls == []
    assert "DOCX Undo verification failed" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["undone"] is False


def test_unsigned_legacy_docx_record_preserves_display_and_refuses_docx_modification(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )
    StateStore(state_path).mark("rec-legacy-docx", "uploaded")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-legacy-docx",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "GMT20260901_G10_S1.mp4",
        "video_id": "LEGACY_VID",
        "video_owned": False,
        "ownership": "pre_existing",
        "link": "https://drive.google.com/file/d/LEGACY_VID/view",
        "docx_updated": True,
        "docx_id": "g10-i1",
        "docx_name": "Legacy_Index.docx",
        "original_cell_xml": ["<w:p><w:r><w:t>Old</w:t></w:r></w:p>"],
    })
    bot = _FakeBot()
    undo_admin._handle_undo_list(bot)
    assert entry_id in json.dumps(bot.sent[-1][1])

    undo_admin._handle_undo_ask(bot, entry_id)
    ask_text = bot.sent[-1][0].lower()
    assert "legacy_index.docx" in ask_text
    assert "no verifiable cryptographic docx undo proof" in ask_text

    drive = FakeDrive({"g10-i1": {"id": "g10-i1", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": False}})
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive.get_calls == []
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert StateStore(state_path).should_hide("rec-legacy-docx") is True


def test_drive_action_receipt_verification_and_reconciliation_guards(undo_env):
    state_path, undo_path = undo_env
    StateStore(state_path).mark_destination("rec-1", "G10:P1", "verified", drive_file_id="DRV_FILE_1")
    entry, drive = _signed_entry_and_drive()
    entry_id = UndoStore(undo_path).add(entry)
    stored = UndoStore(undo_path).get(entry_id)

    # 1. Forged trashed / permanently_deleted status without receipt -> fail closed
    for status in ("trashed", "permanently_deleted"):
        forged = dict(stored, drive_action_status=status)
        assert verify_entry_drive_action_receipt(forged).ok is False
        rec_res = verify_reconciled_drive_action(drive, forged)
        assert rec_res.ok is False
        assert rec_res.outcome == DriveRemovalOutcome.OWNERSHIP_VERIFICATION_FAILED

    # 2. Signed pending_trash receipt cannot be re-labelled as permanently_deleted
    pending_rcpt = create_drive_action_receipt(
        entry=stored,
        action_status="pending_trash",
        issued_at="2026-12-06T01:00:00+00:00",
    )
    upgraded = dict(stored, drive_action_status="permanently_deleted", drive_action_receipt=pending_rcpt)
    assert verify_entry_drive_action_receipt(upgraded).ok is False

    # 3. Signed trashed receipt must still check live Drive metadata (missing metadata / untrashed -> fail closed)
    trashed_rcpt = create_drive_action_receipt(
        entry=stored,
        action_status="trashed",
        issued_at="2026-12-06T01:00:00+00:00",
    )
    trashed_entry = dict(stored, drive_action_status="trashed", drive_action_receipt=trashed_rcpt)
    assert verify_reconciled_drive_action(drive, trashed_entry).ok is False  # Drive has trashed=False
    err_drive = FakeDrive(get_error=_http_error(500, "backendError"))
    assert verify_reconciled_drive_action(err_drive, trashed_entry).outcome == DriveRemovalOutcome.METADATA_UNAVAILABLE
    empty_drive = FakeDrive({})
    assert verify_reconciled_drive_action(empty_drive, trashed_entry).outcome == DriveRemovalOutcome.FILE_NOT_FOUND

    # Only trashed=True + matching metadata permits trashed reconciliation
    drive.metadata_by_id["DRV_FILE_1"]["trashed"] = True
    ok_res = verify_reconciled_drive_action(drive, trashed_entry)
    assert ok_res.ok is True and ok_res.outcome == DriveRemovalOutcome.ALREADY_TRASHED

    # 4. Signed permanently_deleted receipt fails closed if Drive file still exists or metadata unavailable
    del_rcpt = create_drive_action_receipt(
        entry=stored,
        action_status="permanently_deleted",
        issued_at="2026-12-06T01:00:00+00:00",
    )
    del_entry = dict(stored, drive_action_status="permanently_deleted", drive_action_receipt=del_rcpt)
    assert verify_reconciled_drive_action(drive, del_entry).ok is False
    assert verify_reconciled_drive_action(err_drive, del_entry).outcome == DriveRemovalOutcome.METADATA_UNAVAILABLE
    ok_del = verify_reconciled_drive_action(empty_drive, del_entry)
    assert ok_del.ok is True and ok_del.outcome == DriveRemovalOutcome.PERMANENTLY_DELETED

    # 5. Missing file (404) WITHOUT prior signed delete receipt must fail closed in _handle_undo_yes
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=empty_drive):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert StateStore(state_path).get_destination("rec-1", "G10:P1") is not None


def test_preexisting_video_with_signed_docx_undo_reverts_only_docx(undo_env, monkeypatch):
    import docx
    import docx_updater
    import googleapiclient.http as ghttp

    state_path, undo_path = undo_env
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    doc = docx.Document()
    tbl = doc.add_table(rows=1, cols=5)
    for c, h in zip(tbl.rows[0].cells, ["Session #", "Date", "Day", "Content", "Link"]):
        c.text = h
    r = tbl.add_row().cells
    r[0].text, r[1].text, r[4].text = "1", "5/12/2026", "Link"
    buf = io.BytesIO()
    doc.save(buf)
    raw_docx = buf.getvalue()

    class _Down:
        def __init__(self, fh, req):
            self.fh, self.req = fh, req

        def next_chunk(self):
            if getattr(self.req, "data", None):
                self.fh.write(self.req.data)
            return None, True

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _Down)

    docx_drive = FakeDrive({
        "g10-i1": {"id": "g10-i1", "name": "G10_Part1.docx", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": False},
        "PRE_VID": {"id": "PRE_VID", "name": "pre.mp4", "mimeType": "video/mp4", "parents": ["g10-p1"], "trashed": False},
    })
    docx_bytes = {"val": raw_docx}
    docx_drive.get_media = lambda fileId, **_kw: types.SimpleNamespace(data=docx_bytes["val"])

    orig_update = docx_drive.update

    def _update(fileId, body=None, media_body=None, **kwargs):
        req = orig_update(fileId, body=body, **kwargs)
        if media_body is not None:
            orig_exec = req.execute

            def _exec(**_kw):
                data = getattr(media_body, "data", None)
                if data is None and getattr(media_body, "_fd", None) is not None:
                    media_body._fd.seek(0)
                    data = media_body._fd.read()
                if data is None:
                    data = media_body.getbytes()
                docx_bytes["val"] = data
                return orig_exec()

            return _FakeReq(_exec)
        return req

    docx_drive.update = _update

    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 12, 5, 10, 0), key="rec-pre")
    url = "https://drive.google.com/file/d/PRE_VID/view"
    info = docx_updater.update_docx_in_drive(docx_drive, "g10-p1", rec, url, 1, index_file_id="g10-i1", operation_id="op-pre-1")
    assert info["status"] == "updated"

    StateStore(state_path).mark_destination("rec-pre", "G10:P1", "verified", drive_file_id="PRE_VID")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-pre",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "pre.mp4",
        "video_id": "PRE_VID",
        "video_owned": False,
        "ownership": "pre_existing",
        "operation_id": "op-pre-1",
        "link": url,
        "docx_updated": True,
        "docx_id": "g10-i1",
        "docx_name": "G10_Part1.docx",
        "docx_row_label": info["row_label"],
        "original_cell_xml": info["original_cell_xml"],
        "post_cell_xml": info["post_cell_xml"],
        "docx_undo_proof": info["docx_undo_proof"],
        "docx_completion_receipt": info["docx_completion_receipt"],
    })
    docx_drive.update_calls.clear()
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=docx_drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    # Video was never trashed or deleted; only the signed DOCX file update ran.
    assert [c["fileId"] for c in docx_drive.update_calls] == ["g10-i1"]
    assert docx_drive.metadata_by_id["PRE_VID"]["trashed"] is False
    assert docx_drive.delete_calls == []
    reverted = docx.Document(io.BytesIO(docx_bytes["val"]))
    assert "w:hyperlink" not in reverted.tables[0].rows[1].cells[4]._tc.xml
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert StateStore(state_path).get_destination("rec-pre", "G10:P1") is None


def test_docx_undo_aborts_without_overwriting_subsequent_cell_edit(undo_env, monkeypatch):
    import docx
    import docx_updater
    import googleapiclient.http as ghttp

    state_path, undo_path = undo_env
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    doc = docx.Document()
    tbl = doc.add_table(rows=1, cols=5)
    for c, h in zip(tbl.rows[0].cells, ["Session #", "Date", "Day", "Content", "Link"]):
        c.text = h
    r = tbl.add_row().cells
    r[0].text, r[1].text, r[4].text = "1", "5/12/2026", "Link"
    buf = io.BytesIO()
    doc.save(buf)
    raw_docx = buf.getvalue()

    class _Down:
        def __init__(self, fh, req):
            self.fh, self.req = fh, req

        def next_chunk(self):
            if getattr(self.req, "data", None):
                self.fh.write(self.req.data)
            return None, True

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _Down)

    op_id = "op-edit-protect-1"
    vid_proof = create_ownership_proof(
        file_id="EDIT_VID",
        operation_id=op_id,
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    docx_drive = FakeDrive({
        "g10-i1": {"id": "g10-i1", "name": "G10_Part1.docx", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": False},
        "EDIT_VID": {
            "id": "EDIT_VID",
            "name": "edit.mp4",
            "mimeType": "video/mp4",
            "parents": ["g10-p1"],
            "trashed": False,
            "appProperties": build_drive_app_properties(op_id, "g10-p1"),
        },
    })
    docx_bytes = {"val": raw_docx}
    docx_drive.get_media = lambda fileId, **_kw: types.SimpleNamespace(data=docx_bytes["val"])
    orig_update = docx_drive.update

    def _update(fileId, body=None, media_body=None, **kwargs):
        req = orig_update(fileId, body=body, **kwargs)
        if media_body is not None:
            orig_exec = req.execute

            def _exec(**_kw):
                data = getattr(media_body, "data", None)
                if data is None and getattr(media_body, "_fd", None) is not None:
                    media_body._fd.seek(0)
                    data = media_body._fd.read()
                docx_bytes["val"] = data
                return orig_exec()

            return _FakeReq(_exec)
        return req

    docx_drive.update = _update

    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 12, 5, 10, 0), key="rec-edit")
    url = "https://drive.google.com/file/d/EDIT_VID/view"
    info = docx_updater.update_docx_in_drive(docx_drive, "g10-p1", rec, url, 1, index_file_id="g10-i1", operation_id=op_id)
    assert info["status"] == "updated"

    # A person subsequently adds a human note inside the same Link cell!
    edited_doc = docx.Document(io.BytesIO(docx_bytes["val"]))
    edited_doc.tables[0].rows[1].cells[4].add_paragraph("Teacher note: see minutes 12-18")
    edited_buf = io.BytesIO()
    edited_doc.save(edited_buf)
    edited_bytes = edited_buf.getvalue()
    docx_bytes["val"] = edited_bytes

    StateStore(state_path).mark_destination("rec-edit", "G10:P1", "verified", drive_file_id="EDIT_VID")
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-edit",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "edit.mp4",
        "video_id": "EDIT_VID",
        "video_owned": True,
        "ownership": "created_by_this_operation",
        "operation_id": op_id,
        "ownership_proof": vid_proof,
        "link": url,
        "docx_updated": True,
        "docx_id": "g10-i1",
        "docx_name": "G10_Part1.docx",
        "docx_row_label": info["row_label"],
        "original_cell_xml": info["original_cell_xml"],
        "post_cell_xml": info["post_cell_xml"],
        "docx_undo_proof": info["docx_undo_proof"],
        "docx_completion_receipt": info["docx_completion_receipt"],
    })
    docx_drive.update_calls.clear()
    bot = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=docx_drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    # Undo MUST abort without overwriting DOCX or trashing the linked video!
    assert docx_drive.update_calls == []
    assert docx_drive.delete_calls == []
    assert docx_bytes["val"] == edited_bytes
    assert docx_drive.metadata_by_id["EDIT_VID"]["trashed"] is False
    assert "protect later edits" in bot.sent[-1][0].lower()
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert StateStore(state_path).get_destination("rec-edit", "G10:P1")["status"] == "verified"


def test_complete_destination_never_trusts_verified_without_live_checks(undo_env, monkeypatch):
    import docx
    import docx_updater
    import googleapiclient.http as ghttp

    state_path, undo_path = undo_env
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    class _Down:
        def __init__(self, fh, req):
            self.fh, self.req = fh, req

        def next_chunk(self):
            if getattr(self.req, "data", None):
                self.fh.write(self.req.data)
            return None, True

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _Down)

    rec = Recording(
        meeting_id="m-reval",
        meeting_uuid="u-reval",
        topic="G10 Algebra",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id="REC_REVAL",
        file_size=8,
        download_url="https://zoom.invalid/reval",
        recording_type="shared_screen_with_speaker_view",
    )
    fname = build_drive_filename(rec, "G10", 1)
    grade_folder = {"name": "IGCSE", "code": "G10"}
    part_folder = {"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"}
    dest = {
        "grade": "G10",
        "part_number": 1,
        "session_number": 1,
        "within_part_session": 1,
        "folder_id": "g10-p1",
        "index_file_id": "g10-i1",
        "destination_key": "G10:P1",
    }
    state = StateStore(state_path)
    undo = UndoStore(undo_path)
    bot = _FakeBot()

    # 1. Forged destination "verified" with missing/non-existent Drive ID must fail live verification
    state.mark_destination("REC_REVAL", "G10:P1", "verified", drive_file_id="FAKE_MISSING", session_number=1)
    ok_forged = upload_lifecycle.complete_destination(
        bot=bot, drive=FakeDrive({}), zoom=object(), rec=rec,
        grade_folder=grade_folder, folder=part_folder, destination=dest,
        session_num=1, filename=fname, state_store=state, undo=undo,
    )
    assert ok_forged is False
    assert state.get_destination("REC_REVAL", "G10:P1")["status"] == "failed"

    # 2. Restored "needs_revalidation" / "verified" with matching Drive video + ownership + DOCX link -> completes!
    doc = docx.Document()
    tbl = doc.add_table(rows=1, cols=5)
    for c, h in zip(tbl.rows[0].cells, ["Session #", "Date", "Day", "Content", "Link"]):
        c.text = h
    r = tbl.add_row().cells
    r[0].text, r[1].text, r[4].text = "1", "5/12/2026", "Link"
    buf = io.BytesIO()
    doc.save(buf)
    docx_bytes = {"val": buf.getvalue()}

    op_id = "op-reval-ok"
    proof = create_ownership_proof(
        file_id="REAL_VID",
        operation_id=op_id,
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    drive = FakeDrive({
        "REAL_VID": {
            "id": "REAL_VID",
            "name": fname,
            "size": "8",
            "webViewLink": "https://drive.google.com/file/d/REAL_VID/view",
            "trashed": False,
            "parents": ["g10-p1"],
            "appProperties": build_drive_app_properties(op_id, "g10-p1"),
        },
        "g10-i1": {
            "id": "g10-i1",
            "name": "G10_Part1.docx",
            "mimeType": DOCX_MIME,
            "parents": ["g10-p1"],
            "trashed": False,
        },
    })
    drive.get_media = lambda fileId, **_kw: types.SimpleNamespace(data=docx_bytes["val"])
    orig_update = drive.update

    def _upd(fileId, body=None, media_body=None, **kwargs):
        req = orig_update(fileId, body=body, **kwargs)
        if media_body is not None:
            orig_exec = req.execute

            def _exec(**_kw):
                data = getattr(media_body, "data", None)
                if data is None and getattr(media_body, "_fd", None) is not None:
                    media_body._fd.seek(0)
                    data = media_body._fd.read()
                docx_bytes["val"] = data
                return orig_exec()

            return _FakeReq(_exec)
        return req

    drive.update = _upd
    docx_updater.update_docx_in_drive(
        drive, "g10-p1", rec, "https://drive.google.com/file/d/REAL_VID/view", 1, index_file_id="g10-i1"
    )

    state.mark_destination(
        "REC_REVAL",
        "G10:P1",
        "needs_revalidation",
        drive_file_id="REAL_VID",
        web_view_link="https://drive.google.com/file/d/REAL_VID/view",
        video_owned=True,
        ownership_proof=proof,
        session_number=1,
    )
    ok_real = upload_lifecycle.complete_destination(
        bot=bot, drive=drive, zoom=object(), rec=rec,
        grade_folder=grade_folder, folder=part_folder, destination=dest,
        session_num=1, filename=fname, state_store=state, undo=undo,
    )
    assert ok_real is True
    assert state.get_destination("REC_REVAL", "G10:P1")["status"] == "verified"


def _make_docx_revert_harness(monkeypatch, *, session_cell: str, date_cell: str):
    import uuid
    import docx
    import docx_updater
    import googleapiclient.http as ghttp

    doc = docx.Document()
    tbl = doc.add_table(rows=1, cols=5)
    for c, h in zip(tbl.rows[0].cells, ["Session #", "Date", "Day", "Content", "Link"]):
        c.text = h
    r1 = tbl.add_row().cells
    r1[0].text, r1[1].text, r1[4].text = session_cell, date_cell, "Link"
    r2 = tbl.add_row().cells
    r2[0].text, r2[1].text, r2[4].text = "2", "12/12/2026", "Link"
    buf = io.BytesIO()
    doc.save(buf)
    raw = buf.getvalue()

    class _Down:
        def __init__(self, fh, req):
            self.fh, self.req = fh, req

        def next_chunk(self):
            if getattr(self.req, "data", None):
                self.fh.write(self.req.data)
            return None, True

    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _Down)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    op_id = f"op-4b-{uuid.uuid4().hex[:8]}"
    vid_id = "VID_4B_1"
    vid_proof = create_ownership_proof(
        file_id=vid_id,
        operation_id=op_id,
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    drive = FakeDrive({
        "g10-i1": {"id": "g10-i1", "name": "G10_Part1.docx", "mimeType": DOCX_MIME, "parents": ["g10-p1"], "trashed": False},
        vid_id: {
            "id": vid_id,
            "name": "GMT20261205_G10_S1.mp4",
            "mimeType": "video/mp4",
            "parents": ["g10-p1"],
            "trashed": False,
            "appProperties": build_drive_app_properties(op_id, "g10-p1"),
        },
    })
    media_state = {"val": raw}
    drive.get_media = lambda fileId, **_kw: types.SimpleNamespace(data=media_state["val"])
    orig_update = drive.update

    def _upd(fileId, body=None, media_body=None, **kwargs):
        req = orig_update(fileId, body=body, **kwargs)
        if media_body is not None:
            orig_exec = req.execute

            def _exec(**_kw):
                data = getattr(media_body, "data", None)
                if data is None and getattr(media_body, "_fd", None) is not None:
                    media_body._fd.seek(0)
                    data = media_body._fd.read()
                media_state["val"] = data
                return orig_exec()

            return _FakeReq(_exec)
        return req

    drive.update = _upd
    rec = types.SimpleNamespace(local_start=lambda: datetime(2026, 12, 5, 10, 0), key="rec-4b")
    url = f"https://drive.google.com/file/d/{vid_id}/view"
    info = docx_updater.update_docx_in_drive(drive, "g10-p1", rec, url, 1, index_file_id="g10-i1", operation_id=op_id)
    assert info["status"] == "updated"
    drive.update_calls.clear()
    return docx, docx_updater, drive, media_state, info, op_id, vid_id, vid_proof, url


def _seed_4b_undo_entry(state_path, undo_path, info, op_id, vid_id, vid_proof, url):
    StateStore(state_path).mark_destination("rec-4b", "G10:P1", "verified", drive_file_id=vid_id)
    return UndoStore(undo_path).add({
        "rec_key": "rec-4b",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "grade": "G10",
        "part_number": 1,
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "GMT20261205_G10_S1.mp4",
        "video_id": vid_id,
        "video_owned": True,
        "ownership": "created_by_this_operation",
        "operation_id": op_id,
        "ownership_proof": vid_proof,
        "link": url,
        "docx_updated": True,
        "docx_id": "g10-i1",
        "docx_name": "G10_Part1.docx",
        "docx_row_label": info["row_label"],
        "docx_row_mode": info["docx_row_mode"],
        "docx_row_date": info["docx_row_date"],
        "original_cell_xml": info["original_cell_xml"],
        "post_cell_xml": info["post_cell_xml"],
        "docx_undo_proof": info["docx_undo_proof"],
        "docx_completion_receipt": info["docx_completion_receipt"],
    })


def test_docx_session_row_fail_closed_on_cleared_changed_moved_or_mutated_cells(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    for case in (
        "cleared_session_cell",
        "non_numeric_session_cell",
        "changed_session_number",
        "missing_session_column",
        "moved_to_another_row",
        "added_content_in_cell",
        "changed_link_target",
    ):
        StateStore(state_path)._data.clear()
        StateStore(state_path)._save()
        undo_path.write_text("[]", encoding="utf-8")

        docx, _du, drive, media_state, info, op_id, vid_id, vid_proof, url = _make_docx_revert_harness(
            monkeypatch, session_cell="1", date_cell="5/12/2026"
        )
        assert info["docx_row_mode"] == "session"
        assert info["docx_row_date"] == ""

        d = docx.Document(io.BytesIO(media_state["val"]))
        tbl = d.tables[0]
        if case == "cleared_session_cell":
            tbl.rows[1].cells[0].text = ""
        elif case == "non_numeric_session_cell":
            tbl.rows[1].cells[0].text = "TBD"
        elif case == "changed_session_number":
            tbl.rows[1].cells[0].text = "99"
        elif case == "missing_session_column":
            tbl.rows[0].cells[0].text = "Topic"
        elif case == "moved_to_another_row":
            tbl.rows[1].cells[0].text = "99"
            tbl.rows[2].cells[0].text = "1"
        elif case == "added_content_in_cell":
            tbl.rows[1].cells[4].add_paragraph("Extra note")
        elif case == "changed_link_target":
            from docx.oxml.ns import qn as _qn
            for h in tbl.rows[1].cells[4]._tc.xpath(".//w:hyperlink"):
                rid = h.get(_qn("r:id"))
                d.part.rels[rid]._target = "https://drive.google.com/file/d/OTHER_LINK/view"

        mutated_buf = io.BytesIO()
        d.save(mutated_buf)
        mutated_bytes = mutated_buf.getvalue()
        media_state["val"] = mutated_bytes

        entry_id = _seed_4b_undo_entry(state_path, undo_path, info, op_id, vid_id, vid_proof, url)
        bot = _FakeBot()
        with patch.object(undo_admin, "get_drive_service", return_value=drive):
            undo_admin._handle_undo_yes(bot, entry_id)

        assert drive.update_calls == [], case
        assert drive.delete_calls == [], case
        assert media_state["val"] == mutated_bytes, case
        assert drive.metadata_by_id[vid_id]["trashed"] is False, case
        assert UndoStore(undo_path).get(entry_id)["undone"] is False, case


def test_docx_date_based_row_requires_authenticated_date_identity_and_fails_closed(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    docx, docx_updater, drive, media_state, info, op_id, vid_id, vid_proof, url = _make_docx_revert_harness(
        monkeypatch, session_cell="", date_cell="5/12/2026"
    )
    assert info["docx_row_mode"] == "date"
    assert info["docx_row_date"] == "5/12/2026"

    # Negative: altering date cell, clearing date cell, or writing a conflicting session # must abort revert!
    linked_bytes = media_state["val"]
    entry_id = _seed_4b_undo_entry(state_path, undo_path, info, op_id, vid_id, vid_proof, url)

    for neg_case in ("changed_date", "cleared_date", "filled_session"):
        d = docx.Document(io.BytesIO(linked_bytes))
        if neg_case == "changed_date":
            d.tables[0].rows[1].cells[1].text = "6/12/2026"
        elif neg_case == "cleared_date":
            d.tables[0].rows[1].cells[1].text = ""
        elif neg_case == "filled_session":
            d.tables[0].rows[1].cells[0].text = "1"
        nb = io.BytesIO()
        d.save(nb)
        media_state["val"] = nb.getvalue()

        bot = _FakeBot()
        with patch.object(undo_admin, "get_drive_service", return_value=drive):
            undo_admin._handle_undo_yes(bot, entry_id)
        assert drive.update_calls == [], neg_case
        assert drive.metadata_by_id[vid_id]["trashed"] is False, neg_case
        assert UndoStore(undo_path).get(entry_id)["undone"] is False, neg_case

    # Tampering proof row_identity_mode or row_date_text fails cryptographic check
    tampered = dict(UndoStore(undo_path).get(entry_id), docx_row_date="6/12/2026")
    assert verify_entry_docx_undo_authorization(tampered).ok is False

    # Restore unmodified date-matched document -> Undo succeeds!
    media_state["val"] = linked_bytes
    bot_ok = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot_ok, entry_id)

    assert len(drive.update_calls) == 2  # 1 DOCX revert + 1 video trash
    assert drive.metadata_by_id[vid_id]["trashed"] is True
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert docx_updater._link_target(docx.Document(io.BytesIO(media_state["val"])), docx.Document(io.BytesIO(media_state["val"])).tables[0].rows[1].cells[4]) is None


def test_docx_revert_wrong_target_or_video_failure_retry_safety(undo_env, monkeypatch):
    state_path, undo_path = undo_env
    docx, _du, drive, media_state, info, op_id, vid_id, vid_proof, url = _make_docx_revert_harness(
        monkeypatch, session_cell="1", date_cell="5/12/2026"
    )
    entry_id = _seed_4b_undo_entry(state_path, undo_path, info, op_id, vid_id, vid_proof, url)

    # 1. Wrong configured index ID -> fails before touching DOCX or video
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "OTHER_DOCX_ID"}}},
    )
    bot_wrong_idx = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot_wrong_idx, entry_id)
    assert drive.update_calls == []
    assert drive.metadata_by_id[vid_id]["trashed"] is False

    # 2. Wrong destination folder -> fails before touching DOCX or video
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "WRONG_DEST_FOLDER", "index_file_id": "g10-i1"}}},
    )
    bot_wrong_dest = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot_wrong_dest, entry_id)
    assert drive.update_calls == []
    assert drive.metadata_by_id[vid_id]["trashed"] is False

    # 3. Restore config; DOCX succeeds, then video trash raises transient HTTP 503 -> retry finishes cleanly!
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )
    orig_upd = drive.update
    fail_once = {"flag": True}

    def _flaky_vid_update(fileId, body=None, media_body=None, **kwargs):
        if fileId == vid_id and fail_once["flag"]:
            fail_once["flag"] = False
            raise _http_error(503, "transient")
        return orig_upd(fileId, body=body, media_body=media_body, **kwargs)

    drive.update = _flaky_vid_update
    bot_retry = _FakeBot()
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot_retry, entry_id)

    # DOCX was reverted (1 update_call on g10-i1), video was not trashed yet, Undo remains incomplete for retry
    assert len(drive.update_calls) == 1
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert drive.metadata_by_id[vid_id]["trashed"] is False

    # Retry succeeds without repeating DOCX update
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot_retry, entry_id)
    assert drive.metadata_by_id[vid_id]["trashed"] is True
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
