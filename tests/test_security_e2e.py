"""End-to-end and cross-feature security integration tests (Phases 1-3 combined).

All scenarios run strictly offline using temporary files, fake Telegram updates,
fake Zoom streams, and fake Google Drive services.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
import zipfile

import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docx
import backup_restore
import bot_runtime
import config
import drive_api
import googleapiclient.http as ghttp
import telegram_bot
import undo_admin
import upload_lifecycle
from backup_restore import (
    EXPECTED_MANIFEST_FILENAME,
    EXPECTED_STATE_FILENAME,
    EXPECTED_UNDO_FILENAME,
    RestoreOutcome,
    restore_backup_archive,
)
from models import Recording
from state import StateStore
from telegram_bot import TelegramBot
from undo_ownership import (
    DESTINATION_FOLDER_KEY,
    DOCX_MIME,
    OPERATION_ID_KEY,
    OWNERSHIP_MARKER_KEY,
    OWNERSHIP_MARKER_VALUE,
    build_drive_app_properties,
    create_backup_manifest,
    create_docx_undo_proof,
    create_drive_action_receipt,
    create_ownership_proof,
)
from undo_store import UndoStore
from utils import build_drive_filename


class _SimulatedCrash(BaseException):
    """Abrupt interruption bypassing ordinary exception cleanup."""


def _http_error(status: int, reason: str = "error") -> HttpError:
    resp = types.SimpleNamespace(status=status, reason=reason)
    return HttpError(resp, json.dumps({"error": {"message": reason}}).encode("utf-8"))


class _FakeReq:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, **_kwargs):
        return self._fn()


class FakeDrive:
    def __init__(self, metadata_by_id: dict[str, dict] | None = None, media_by_id: dict[str, bytes] | None = None):
        self.metadata_by_id = metadata_by_id or {}
        self.media_by_id = media_by_id or {}
        self.get_error = None
        self.update_error_once = None
        self.get_calls: list[dict] = []
        self.get_media_calls: list[dict] = []
        self.update_calls: list[dict] = []
        self.delete_calls: list[dict] = []

    def files(self):
        return self

    def list(self, q=None, **_kwargs):
        name_match = re.search(r"name\s*=\s*'([^']*)'", q) if isinstance(q, str) else None
        wanted_name = name_match.group(1) if name_match else None
        files = [
            dict(meta)
            for meta in self.metadata_by_id.values()
            if not meta.get("trashed") and (wanted_name is None or meta.get("name") == wanted_name)
        ]
        return _FakeReq(lambda: {"files": files})

    def get(self, fileId, **kwargs):
        self.get_calls.append({"fileId": fileId, **kwargs})

        def _exec():
            if self.get_error is not None:
                raise self.get_error
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            return dict(self.metadata_by_id[fileId])

        return _FakeReq(_exec)

    def get_media(self, fileId, **kwargs):
        self.get_media_calls.append({"fileId": fileId, **kwargs})
        return types.SimpleNamespace(data=self.media_by_id.get(fileId, b""))

    def update(self, fileId, body=None, media_body=None, **kwargs):
        self.update_calls.append({"fileId": fileId, "body": body, "media_body": bool(media_body), **kwargs})

        def _read_media(media):
            data = getattr(media, "data", None)
            if data is not None:
                return data
            fd = getattr(media, "_fd", None)
            if fd is not None:
                fd.seek(0)
                return fd.read()
            return media.getbytes()

        def _exec():
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            if media_body is not None:
                self.media_by_id[fileId] = _read_media(media_body)
            if isinstance(body, dict) and "trashed" in body:
                # Simulate Drive accepting the change before optional transport failure/timeout
                self.metadata_by_id[fileId]["trashed"] = body["trashed"]
            if self.update_error_once is not None:
                err = self.update_error_once
                self.update_error_once = None
                raise err
            return dict(self.metadata_by_id[fileId])

        return _FakeReq(_exec)

    def delete(self, fileId, **kwargs):
        self.delete_calls.append({"fileId": fileId, **kwargs})

        def _exec():
            if fileId not in self.metadata_by_id:
                raise _http_error(404, "notFound")
            self.metadata_by_id.pop(fileId, None)
            return {}

        return _FakeReq(_exec)


class _FakeMediaDownload:
    def __init__(self, fh, req):
        self.fh = fh
        self.req = req

    def next_chunk(self):
        data = getattr(self.req, "data", b"")
        if data:
            self.fh.write(data)
        return None, True


def _make_binary_docx_bytes(session_num: int = 1, date_str: str = "5/12/2026") -> bytes:
    d = docx.Document()
    t = d.add_table(rows=1, cols=5)
    for c, h in zip(t.rows[0].cells, ["Session #", "Date", "Day", "Content", "Link"]):
        c.text = h
    r = t.add_row().cells
    r[0].text, r[1].text, r[4].text = str(session_num), date_str, "Link"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _make_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _make_signed_zip(
    state_bytes: bytes,
    undo_bytes: bytes,
    *,
    secret: str = "4f8a21c903d75b62e819a04c3f7e2d519a8c604b2f1e3d7c5a9b8071625344ef",
) -> bytes:
    manifest = create_backup_manifest(
        state_sha256=hashlib.sha256(state_bytes).hexdigest(),
        undo_sha256=hashlib.sha256(undo_bytes).hexdigest(),
        created_at=datetime.now(timezone.utc).isoformat(),
        secret=secret,
    )
    return _make_zip([
        (EXPECTED_STATE_FILENAME, state_bytes),
        (EXPECTED_UNDO_FILENAME, undo_bytes),
        (EXPECTED_MANIFEST_FILENAME, json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")),
    ])


@pytest.fixture(autouse=True)
def _no_real_telegram_http(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError(f"Unexpected real HTTP call during E2E test: {args!r}")

    monkeypatch.setattr(telegram_bot.requests, "get", _blocked)
    monkeypatch.setattr(telegram_bot.requests, "post", _blocked)


@pytest.fixture()
def e2e_env(tmp_path: Path, monkeypatch):
    state_path = tmp_path / "processed.json"
    undo_path = tmp_path / "undo_history.json"
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    monkeypatch.setattr(config, "UNDO_FILE", undo_path)
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "e2e-bot-token")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "-100555666")
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "1001")
    monkeypatch.setattr(config, "TELEGRAM_WEBHOOK_SECRET", "e2e-hook-secret")
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "4f8a21c903d75b62e819a04c3f7e2d519a8c604b2f1e3d7c5a9b8071625344ef")
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY", False)
    monkeypatch.setattr(config, "UNDO_DELETE_PERMANENTLY_REQUESTED", False)
    monkeypatch.setattr(config, "UNDO_PERMANENT_DELETE_CONFIRM", "")
    return state_path, undo_path


def _telegram_bot(downloads: dict[str, bytes] | None = None) -> TelegramBot:
    bot = TelegramBot.__new__(TelegramBot)
    bot.token = config.TELEGRAM_BOT_TOKEN
    bot.chat_id = str(config.TELEGRAM_CHAT_ID)
    bot.authorized_user_ids = config.TELEGRAM_AUTHORIZED_USER_IDS
    bot.base_url = f"https://api.telegram.org/bot{bot.token}"
    bot.offset = 0
    bot._queue = []
    bot._multi_state = None
    bot.sent = []
    bot.docs = []
    bot.callbacks = []
    bot.downloads = downloads or {}
    bot.send_message = lambda text, reply_markup=None: (bot.sent.append((text, reply_markup)) or len(bot.sent))
    bot.send_document = lambda data, filename: (bot.docs.append((data, filename)) or len(bot.docs))
    bot.edit_message = lambda *_args, **_kwargs: None
    bot.answer_callback = lambda cb_id, text="": bot.callbacks.append((cb_id, text))
    bot.get_document_file = lambda file_id: bot.downloads.get(file_id)
    return bot


# --------------------------------------------------------------------------- #
# Required E2E Scenarios A, B, C, D
# --------------------------------------------------------------------------- #

def test_scenario_a_unauthorized_backup_submission_rejected_before_state_mutation(e2e_env):
    state_path, undo_path = e2e_env
    orig_state = b'{"rec-orig":{"status":"uploaded"}}'
    orig_undo = b'[{"id":"u-orig","rec_key":"rec-orig","undone":false}]'
    state_path.write_bytes(orig_state)
    undo_path.write_bytes(orig_undo)

    malicious_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, b'{"rec-evil":{"status":"uploaded"}}'),
        (EXPECTED_UNDO_FILENAME, b'[{"id":"u-evil","rec_key":"rec-evil","video_id":"VICTIM","video_owned":true}]'),
    ])
    bot = _telegram_bot({"doc-unauth": malicious_zip})
    drive = FakeDrive({"VICTIM": {"id": "VICTIM", "trashed": False, "parents": ["g10-p1"]}})

    unauth_doc_update = {
        "update_id": 100,
        "message": {
            "from": {"id": 9999},  # Unauthorized member in allowed group
            "chat": {"id": -100555666},
            "document": {"file_id": "doc-unauth", "file_name": "malicious.zip"},
        },
    }

    # Test both direct update processing and webhook endpoint path
    with patch.object(bot_runtime, "_handle_restore_from_telegram") as restore_mock, \
         patch.object(undo_admin, "get_drive_service", return_value=drive):
        assert bot.process_update(unauth_doc_update) is None
        app = bot_runtime._create_webhook_app(bot)
        resp = app.test_client().post(
            f"/webhook/{bot.token}",
            headers={"X-Telegram-Bot-Api-Secret-Token": "e2e-hook-secret"},
            json=unauth_doc_update,
        )
        assert resp.status_code == 200
        assert bot._queue == []
        restore_mock.assert_not_called()

    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert bot.sent == []


def test_scenario_b_malicious_backup_with_forged_ownership_produces_zero_drive_deletes(e2e_env):
    state_path, undo_path = e2e_env
    orig_state = b'{"rec-orig":{"status":"uploaded"}}'
    orig_undo = b'[]'
    state_path.write_bytes(orig_state)
    undo_path.write_bytes(orig_undo)

    # Syntactically valid backup with plausible forged ownership claims targeting DUMMY_VICTIM_ID
    forged_state = json.dumps({
        "rec-forged": {"status": "uploaded", "at": "2026-12-05T10:00:00+00:00", "topic": "Forged"}
    }).encode("utf-8")
    forged_undo = json.dumps([
        {
            "id": "forged-1",
            "at": "2026-12-05T10:00:00+00:00",
            "undone": False,
            "rec_key": "rec-forged",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "grade": "G10",
            "destination_folder_id": "g10-p1",
            "session": 9,
            "video_name": "GMT20261205_G10_S9.mp4",
            "video_id": "DUMMY_VICTIM_ID",
            "video_uploaded": True,
            "video_owned": True,
            "ownership": "created_by_this_operation",
            "docx_updated": False,
        }
    ]).encode("utf-8")
    forged_zip = _make_signed_zip(forged_state, forged_undo)

    bot = _telegram_bot({"doc-forged": forged_zip})
    drive = FakeDrive({
        "DUMMY_VICTIM_ID": {
            "id": "DUMMY_VICTIM_ID",
            "name": "unrelated_important_video.mp4",
            "trashed": False,
            "parents": ["g10-p1"],
        }
    })

    # Step 1: Authorized user uploads backup ZIP -> goes through real restore handler
    doc_update = {
        "update_id": 200,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "doc-forged", "file_name": "forged.zip"},
        },
    }
    cmd, arg = bot.process_update(doc_update)
    assert cmd == "restore"
    bot_runtime._dispatch_bot_command(bot, cmd, arg)
    assert "Restore complete" in bot.sent[-1][0]
    assert UndoStore(undo_path).get("forged-1")["video_owned"] is True

    # Step 2: Authorized user submits the restored entry to Undo (/undo -> undo: -> undoyes:)
    cmd_list, arg_list = bot.process_update({
        "update_id": 201,
        "message": {"from": {"id": 1001}, "chat": {"id": -100555666}, "text": "/undo"},
    })
    bot_runtime._dispatch_bot_command(bot, cmd_list, arg_list)
    assert "forged-1" in json.dumps(bot.sent[-1][1])

    cmd_yes, arg_yes = bot.process_update({
        "update_id": 202,
        "callback_query": {
            "id": "cb-forged-yes",
            "from": {"id": 1001},
            "message": {"chat": {"id": -100555666}},
            "data": "undoyes:forged-1",
        },
    })
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, cmd_yes, arg_yes)

    # Expected: zero destructive Drive calls!
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert drive.metadata_by_id["DUMMY_VICTIM_ID"]["trashed"] is False
    assert "Ownership verification failed" in bot.sent[-1][0]
    assert UndoStore(undo_path).get("forged-1")["undone"] is False


def test_scenario_c_legitimate_restored_ownership_requires_matching_proof_and_metadata(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    rec = Recording(
        meeting_id="m-legit",
        meeting_uuid="u-legit",
        topic="G10 Chemistry",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id="ZOOM_LEGIT",
        file_size=8,
        download_url="https://zoom.invalid/legit",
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
        drive.metadata_by_id["LEGIT_DRV_ID"] = {
            "id": "LEGIT_DRV_ID",
            "name": json["name"],
            "size": "8",
            "webViewLink": "https://drive.google.com/file/d/LEGIT_DRV_ID/view",
            "trashed": False,
            "parents": list(json["parents"]),
            "appProperties": dict(json["appProperties"]),
            "createdTime": "2026-12-05T10:01:00+00:00",
        }
        return types.SimpleNamespace(status_code=200, headers={"Location": "https://upload.invalid/legit"}, text="")

    def fake_put(url, headers=None, data=None, timeout=None):
        return types.SimpleNamespace(status_code=200, headers={}, json=lambda: {"id": "LEGIT_DRV_ID"}, text="")

    bot = _telegram_bot()
    grade_folder = {"name": "IGCSE", "code": "G10", "token_file": undo_path.parent / "tok.json"}
    part_folder = {"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"}
    dest = {
        "grade": "G10", "part_number": 1, "session_number": 1, "within_part_session": 1,
        "folder_id": "g10-p1", "index_file_id": "g10-i1", "destination_key": "G10:P1",
    }

    with patch.object(drive_api, "_load_google_credentials", return_value=FakeCreds()), \
         patch.object(drive_api.requests, "post", side_effect=fake_post), \
         patch.object(drive_api.requests, "put", side_effect=fake_put), \
         patch.object(upload_lifecycle, "update_docx_in_drive", return_value={"status": "already_linked", "file_id": "g10-i1"}):
        ok = upload_lifecycle.complete_destination(
            bot=bot, drive=drive, zoom=FakeZoom(), rec=rec,
            grade_folder=grade_folder, folder=part_folder, destination=dest,
            session_num=1, filename=fname,
            state_store=StateStore(state_path), undo=UndoStore(undo_path),
        )
    assert ok is True

    # Back up, wipe local state, then restore via Telegram document handler
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 300,
        "message": {"from": {"id": 1001}, "chat": {"id": -100555666}, "text": "/backup"},
    }))
    backup_bytes, backup_name = bot.docs[-1]
    state_path.write_text("{}", encoding="utf-8")
    undo_path.write_text("[]", encoding="utf-8")

    bot.downloads["legit-bak"] = backup_bytes
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 301,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "legit-bak", "file_name": backup_name},
        },
    }))
    assert "Restore complete" in bot.sent[-1][0]

    restored_entry = UndoStore(undo_path).recent()[0]
    entry_id = restored_entry["id"]

    # Negative check: if Drive appProperties mismatch, even a validly signed restored record is denied!
    saved_props = dict(drive.metadata_by_id["LEGIT_DRV_ID"]["appProperties"])
    drive.metadata_by_id["LEGIT_DRV_ID"]["appProperties"] = {OWNERSHIP_MARKER_KEY: OWNERSHIP_MARKER_VALUE, OPERATION_ID_KEY: "other"}
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 302,
            "callback_query": {
                "id": "cb-mismatch",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": f"undoyes:{entry_id}",
            },
        }))
    assert drive.update_calls == []
    assert drive.delete_calls == []

    # Negative check: if HMAC secret changed, restored record is denied!
    drive.metadata_by_id["LEGIT_DRV_ID"]["appProperties"] = saved_props
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "91c4e72b85a03d61f2948c7e0a5b3d17c6e4a28091b7d3f5e8c2a094765213de")
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 303,
            "callback_query": {
                "id": "cb-rot",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": f"undoyes:{entry_id}",
            },
        }))
    assert drive.update_calls == []

    # Positive check: with original secret and matching live Drive metadata, trash succeeds!
    monkeypatch.setattr(config, "UNDO_OWNERSHIP_HMAC_SECRET", "4f8a21c903d75b62e819a04c3f7e2d519a8c604b2f1e3d7c5a9b8071625344ef")
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 304,
            "callback_query": {
                "id": "cb-ok",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": f"undoyes:{entry_id}",
            },
        }))
    assert len(drive.update_calls) == 1
    assert drive.metadata_by_id["LEGIT_DRV_ID"]["trashed"] is True
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert StateStore(state_path).get_destination("ZOOM_LEGIT", "G10:P1") is None


def test_scenario_d_interrupted_restore_recovers_consistent_previous_state_on_startup(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    prev_state = json.dumps({"prev-rec": {"status": "uploaded", "topic": "Previous"}}).encode("utf-8")
    prev_undo = json.dumps([{"id": "u-prev", "rec_key": "prev-rec", "undone": False}]).encode("utf-8")
    state_path.write_bytes(prev_state)
    undo_path.write_bytes(prev_undo)

    new_zip = _make_signed_zip(
        json.dumps({"new-rec": {"status": "uploaded", "topic": "New"}}).encode("utf-8"),
        json.dumps([{"id": "u-new", "rec_key": "new-rec", "undone": False}]).encode("utf-8"),
    )
    bot = _telegram_bot({"doc-crash": new_zip})
    real_replace = backup_restore._atomic_replace_file

    def crash_between_replacements(src: Path, dst: Path) -> None:
        if dst == undo_path:
            raise _SimulatedCrash("power loss between processed.json and undo_history.json")
        real_replace(src, dst)

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", crash_between_replacements)
    with pytest.raises(_SimulatedCrash):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 400,
            "message": {
                "from": {"id": 1001},
                "chat": {"id": -100555666},
                "document": {"file_id": "doc-crash", "file_name": "new.zip"},
            },
        }))

    # Verify partial state existed mid-crash, then restart bot_mode startup recovery
    assert json.loads(state_path.read_text(encoding="utf-8"))["new-rec"]["status"] == "manual_reconciliation"
    assert undo_path.read_bytes() == prev_undo
    assert (state_path.parent / ".restore_tx_journal.json").exists()

    monkeypatch.setattr(backup_restore, "_atomic_replace_file", real_replace)
    monkeypatch.setattr(config, "TELEGRAM_USE_WEBHOOK", False)
    monkeypatch.setattr(config, "SCHEDULED_RUN_TIME", "")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("ENABLE_HEALTH_CHECK", raising=False)

    restarted_bot = _telegram_bot()
    restarted_bot.has_valid_authorization = lambda: True

    def assert_recovered_before_commands():
        assert state_path.read_bytes() == prev_state
        assert undo_path.read_bytes() == prev_undo
        assert StateStore(state_path).get("prev-rec")["status"] == "uploaded"
        assert StateStore(state_path).get("new-rec") is None
        assert UndoStore(undo_path).get("u-prev")["rec_key"] == "prev-rec"
        assert UndoStore(undo_path).get("u-new") is None
        raise KeyboardInterrupt()

    restarted_bot.listen_for_command = assert_recovered_before_commands
    with patch.object(bot_runtime, "TelegramBot", return_value=restarted_bot), \
         patch.object(bot_runtime.signal, "signal"):
        bot_runtime.bot_mode(dry_run=True)

    assert any("Startup recovery completed" in text for text, _ in restarted_bot.sent)


# --------------------------------------------------------------------------- #
# Cross-Feature & Fault-Injection Tests
# --------------------------------------------------------------------------- #

def test_repeated_undo_and_repeated_restore_attempts_are_idempotent(e2e_env):
    state_path, undo_path = e2e_env
    from undo_ownership import build_drive_app_properties, create_ownership_proof

    proof = create_ownership_proof(
        file_id="VID_REP",
        operation_id="op-rep-1",
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    backup_zip = _make_signed_zip(
        json.dumps({"rec-rep": {"status": "uploaded"}}).encode("utf-8"),
        json.dumps([{
            "id": "u-rep",
            "at": "2026-12-05T10:00:00+00:00",
            "undone": False,
            "rec_key": "rec-rep",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "destination_folder_id": "g10-p1",
            "session": 1,
            "video_name": "GMT20261205_G10_S1.mp4",
            "video_id": "VID_REP",
            "video_owned": True,
            "operation_id": "op-rep-1",
            "ownership_proof": proof,
            "docx_updated": False,
        }]).encode("utf-8"),
    )
    bot = _telegram_bot({"rep-zip": backup_zip})

    # Repeated restore attempts
    for idx in range(2):
        cmd, arg = bot.process_update({
            "update_id": 500 + idx,
            "message": {"from": {"id": 1001}, "chat": {"id": -100555666}, "document": {"file_id": "rep-zip", "file_name": "rep.zip"}},
        })
        bot_runtime._dispatch_bot_command(bot, cmd, arg)
        assert "Restore complete" in bot.sent[-1][0]

    drive = FakeDrive({
        "VID_REP": {
            "id": "VID_REP",
            "trashed": False,
            "parents": ["g10-p1"],
            "appProperties": build_drive_app_properties("op-rep-1", "g10-p1"),
        }
    })
    # Repeated Undo requests
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        for idx in range(2):
            cmd, arg = bot.process_update({
                "update_id": 510 + idx,
                "callback_query": {
                    "id": f"cb-rep-{idx}",
                    "from": {"id": 1001},
                    "message": {"chat": {"id": -100555666}},
                    "data": "undoyes:u-rep",
                },
            })
            bot_runtime._dispatch_bot_command(bot, cmd, arg)

    assert len(drive.update_calls) == 1
    assert "already undone" in bot.sent[-1][0].lower()


def test_duplicate_backup_records_and_duplicate_json_keys_are_rejected(e2e_env):
    state_path, undo_path = e2e_env
    orig_state = b'{"keep":{"status":"uploaded"}}'
    orig_undo = b'[{"id":"keep-u","rec_key":"keep","undone":false}]'
    state_path.write_bytes(orig_state)
    undo_path.write_bytes(orig_undo)

    dup_json_keys = _make_zip([
        (EXPECTED_STATE_FILENAME, b'{"r1":{"status":"uploaded"},"r1":{"status":"failed"}}'),
        (EXPECTED_UNDO_FILENAME, b"[]"),
    ])
    dup_undo_ids = _make_zip([
        (EXPECTED_STATE_FILENAME, b"{}"),
        (EXPECTED_UNDO_FILENAME, json.dumps([
            {"id": "same", "rec_key": "a", "undone": False},
            {"id": "same", "rec_key": "b", "undone": False},
        ]).encode("utf-8")),
    ])
    for archive in (dup_json_keys, dup_undo_ids):
        res = restore_backup_archive(archive, state_path, undo_path)
        assert res.ok is False
        assert res.outcome == RestoreOutcome.INVALID_STATE_STRUCTURE
        assert state_path.read_bytes() == orig_state
        assert undo_path.read_bytes() == orig_undo


def test_concurrent_restore_attempts_preserve_consistent_paired_state(e2e_env):
    state_path, undo_path = e2e_env
    archives = []
    for i in range(6):
        s = json.dumps({f"rec-{i}": {"status": "uploaded", "topic": f"Topic {i}"}}).encode("utf-8")
        u = json.dumps([{"id": f"u-{i}", "rec_key": f"rec-{i}", "undone": False}]).encode("utf-8")
        archives.append(_make_signed_zip(s, u))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda data: restore_backup_archive(data, state_path, undo_path), archives))

    assert all(r.ok and r.outcome == RestoreOutcome.SUCCESS for r in results)
    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    final_undo = json.loads(undo_path.read_text(encoding="utf-8"))
    assert len(final_state) == 1
    assert len(final_undo) == 1
    state_rec = next(iter(final_state))
    assert final_undo[0]["rec_key"] == state_rec  # Consistent matched pair, never torn!
    assert not (state_path.parent / ".restore_tx_journal.json").exists()
    assert not (state_path.parent / ".restore_tx").exists()


def test_restore_while_another_operation_writes_state_never_corrupts_or_tears(e2e_env):
    state_path, undo_path = e2e_env
    StateStore(state_path).mark("init", "uploaded")
    UndoStore(undo_path).add({"rec_key": "init", "video_id": "V0"})

    archive = _make_signed_zip(
        json.dumps({"restored": {"status": "uploaded"}}).encode("utf-8"),
        json.dumps([{"id": "u-restored", "rec_key": "restored", "undone": False}]).encode("utf-8"),
    )

    errors: list[BaseException] = []
    stop = threading.Event()

    def writer():
        try:
            for idx in range(25):
                if stop.is_set():
                    break
                st = StateStore(state_path)
                st.mark(f"live-{idx}", "uploaded")
                un = UndoStore(undo_path)
                un.add({"rec_key": f"live-{idx}", "video_id": f"V{idx}"})
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=writer)
    t.start()
    try:
        for _ in range(10):
            res = restore_backup_archive(archive, state_path, undo_path)
            assert res.ok and res.outcome == RestoreOutcome.SUCCESS
    finally:
        stop.set()
        t.join(timeout=5)

    assert not errors
    # Both files must remain strictly valid JSON and readable by stores.
    StateStore(state_path)
    UndoStore(undo_path)


def test_drive_timeout_after_trash_accepted_reconciles_safely_on_retry(e2e_env):
    state_path, undo_path = e2e_env
    from undo_ownership import build_drive_app_properties, create_ownership_proof

    StateStore(state_path).mark_destination("rec-to", "G10:P1", "verified", drive_file_id="VID_TO")
    proof = create_ownership_proof(
        file_id="VID_TO",
        operation_id="op-timeout-1",
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-to",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 2,
        "video_name": "GMT20261205_G10_S2.mp4",
        "video_id": "VID_TO",
        "video_owned": True,
        "operation_id": "op-timeout-1",
        "ownership_proof": proof,
        "docx_updated": False,
    })

    drive = FakeDrive({
        "VID_TO": {
            "id": "VID_TO",
            "trashed": False,
            "parents": ["g10-p1"],
            "appProperties": build_drive_app_properties("op-timeout-1", "g10-p1"),
        }
    })
    drive.update_error_once = TimeoutError("socket read timed out after Drive accepted trash")
    bot = _telegram_bot()

    # Attempt 1: Drive updates trashed=True then times out before responding
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert len(drive.update_calls) == 1
    assert drive.metadata_by_id["VID_TO"]["trashed"] is True
    assert "may already have accepted it" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert UndoStore(undo_path).get(entry_id)["drive_action_status"] == "pending_trash"

    # Attempt 2: Retry safely detects trashed=True via read-only files().get and reconciles
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        undo_admin._handle_undo_yes(bot, entry_id)

    assert len(drive.update_calls) == 1  # No duplicate destructive request!
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert StateStore(state_path).get_destination("rec-to", "G10:P1") is None


def test_missing_or_expired_credentials_preserve_state_and_make_no_destructive_calls(e2e_env):
    state_path, undo_path = e2e_env
    from undo_ownership import build_drive_app_properties, create_ownership_proof

    StateStore(state_path).mark_destination("rec-auth", "G10:P1", "verified", drive_file_id="VID_AUTH")
    proof = create_ownership_proof(
        file_id="VID_AUTH",
        operation_id="op-auth-1",
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    entry_id = UndoStore(undo_path).add({
        "rec_key": "rec-auth",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 3,
        "video_name": "GMT20261205_G10_S3.mp4",
        "video_id": "VID_AUTH",
        "video_owned": True,
        "operation_id": "op-auth-1",
        "ownership_proof": proof,
        "docx_updated": False,
    })
    bot = _telegram_bot()

    # Case 1: Missing/expired OAuth refresh failure during get_drive_service
    with patch.object(undo_admin, "get_drive_service", side_effect=RefreshError("token expired or revoked")):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert "Google Drive auth failed" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["undone"] is False

    # Case 2: Drive returns HTTP 401 when retrieving live file metadata
    drive_401 = FakeDrive({
        "VID_AUTH": {
            "id": "VID_AUTH",
            "trashed": False,
            "parents": ["g10-p1"],
            "appProperties": build_drive_app_properties("op-auth-1", "g10-p1"),
        }
    })
    drive_401.get_error = _http_error(401, "invalidCredentials")
    with patch.object(undo_admin, "get_drive_service", return_value=drive_401):
        undo_admin._handle_undo_yes(bot, entry_id)
    assert drive_401.update_calls == []
    assert drive_401.delete_calls == []
    assert "Drive metadata could not be retrieved" in bot.sent[-1][0]
    assert UndoStore(undo_path).get(entry_id)["undone"] is False
    assert StateStore(state_path).get_destination("rec-auth", "G10:P1")["status"] == "verified"


def test_restart_with_incomplete_and_committed_restore_journals(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    orig_state = json.dumps({"orig": {"status": "uploaded"}}).encode("utf-8")
    orig_undo = json.dumps([{"id": "u-orig", "rec_key": "orig", "undone": False}]).encode("utf-8")
    state_path.write_bytes(orig_state)
    undo_path.write_bytes(orig_undo)

    # 1. Incomplete 'rolling_back' journal simulated on disk
    tx_id = "tx-incomplete-1"
    tx_dir = state_path.parent / ".restore_tx" / tx_id
    rb_dir = tx_dir / "rollback"
    rb_dir.mkdir(parents=True)
    rb_state = rb_dir / "processed.json"
    rb_undo = rb_dir / "undo_history.json"
    rb_state.write_bytes(orig_state)
    rb_undo.write_bytes(orig_undo)
    state_path.write_text('{"corrupt_partial":{"status":"uploaded"}}', encoding="utf-8")
    journal_path = state_path.parent / ".restore_tx_journal.json"
    journal_path.write_text(json.dumps({
        "tx_id": tx_id,
        "phase": "rolling_back",
        "state_path": str(state_path),
        "undo_path": str(undo_path),
        "rollback_state_path": str(rb_state),
        "rollback_undo_path": str(rb_undo),
        "had_original_state": True,
        "had_original_undo": True,
    }), encoding="utf-8")

    monkeypatch.setattr(config, "TELEGRAM_USE_WEBHOOK", False)
    monkeypatch.setattr(config, "SCHEDULED_RUN_TIME", "")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("ENABLE_HEALTH_CHECK", raising=False)

    bot1 = _telegram_bot()
    bot1.has_valid_authorization = lambda: True
    bot1.listen_for_command = MagicMock(side_effect=KeyboardInterrupt)
    with patch.object(bot_runtime, "TelegramBot", return_value=bot1), patch.object(bot_runtime.signal, "signal"):
        bot_runtime.bot_mode(dry_run=True)

    assert state_path.read_bytes() == orig_state
    assert undo_path.read_bytes() == orig_undo
    assert not journal_path.exists()
    assert not (state_path.parent / ".restore_tx").exists()

    # 2. Restart after a successful restore ('committed' phase) before cleanup
    committed_state = json.dumps({"committed": {"status": "uploaded"}}).encode("utf-8")
    committed_undo = json.dumps([{"id": "u-committed", "rec_key": "committed", "undone": False}]).encode("utf-8")
    zip_committed = _make_signed_zip(committed_state, committed_undo)
    with patch.object(
        backup_restore,
        "_cleanup_temp_artifacts",
        side_effect=_SimulatedCrash("killed post-commit before cleanup"),
    ):
        with pytest.raises(_SimulatedCrash):
            restore_backup_archive(zip_committed, state_path, undo_path)

    bot2 = _telegram_bot()
    bot2.has_valid_authorization = lambda: True
    bot2.listen_for_command = MagicMock(side_effect=KeyboardInterrupt)
    with patch.object(bot_runtime, "TelegramBot", return_value=bot2), patch.object(bot_runtime.signal, "signal"):
        bot_runtime.bot_mode(dry_run=True)

    assert StateStore(state_path).get("committed")["status"] == "manual_reconciliation"
    assert undo_path.read_bytes() == committed_undo
    assert not journal_path.exists()
    assert not (state_path.parent / ".restore_tx").exists()


# --------------------------------------------------------------------------- #
# Phase 6 Mandatory Malicious-Backup & DOCX/Action-Receipt E2E Scenarios
# --------------------------------------------------------------------------- #

def test_scenario_e_malicious_backup_docx_undo_produces_zero_docx_drive_requests(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _FakeMediaDownload)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )
    arb_docx_bytes = _make_binary_docx_bytes(1, "5/12/2026")
    drive = FakeDrive(
        metadata_by_id={
            "ARBITRARY_DOCX_ID": {
                "id": "ARBITRARY_DOCX_ID",
                "name": "Victim_External.docx",
                "mimeType": DOCX_MIME,
                "parents": ["g10-p1"],
                "trashed": False,
            },
            "g10-i1": {
                "id": "g10-i1",
                "name": "G10_Part1.docx",
                "mimeType": DOCX_MIME,
                "parents": ["g10-p1"],
                "trashed": False,
            },
        },
        media_by_id={"ARBITRARY_DOCX_ID": arb_docx_bytes, "g10-i1": arb_docx_bytes},
    )

    malicious_state = json.dumps({
        "rec-docx-evil": {"status": "uploaded", "topic": "Forged DOCX Undo"}
    }).encode("utf-8")
    malicious_undo = json.dumps([
        {
            "id": "evil-docx-1",
            "at": "2026-12-06T01:00:00+00:00",
            "undone": False,
            "rec_key": "rec-docx-evil",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "grade": "G10",
            "part_number": 1,
            "destination_folder_id": "g10-p1",
            "session": 1,
            "video_name": "GMT20261205_G10_S1.mp4",
            "link": "https://example.invalid/video",
            "docx_updated": True,
            "docx_id": "ARBITRARY_DOCX_ID",
            "docx_name": "Victim_External.docx",
            "original_cell_xml": ["<w:p><w:r><w:t>Injected XML</w:t></w:r></w:p>"],
        }
    ]).encode("utf-8")
    malicious_zip = _make_signed_zip(malicious_state, malicious_undo)

    bot = _telegram_bot({"docx-evil": malicious_zip})
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 600,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "docx-evil", "file_name": "evil_docx.zip"},
        },
    }))
    assert "Restore complete" in bot.sent[-1][0]

    # Listing & ask preserve historical display while clearly showing DOCX is unverified/untouched
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 601,
        "message": {"from": {"id": 1001}, "chat": {"id": -100555666}, "text": "/undo"},
    }))
    assert "evil-docx-1" in json.dumps(bot.sent[-1][1])

    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 602,
        "callback_query": {
            "id": "cb-evil-docx-ask",
            "from": {"id": 1001},
            "message": {"chat": {"id": -100555666}},
            "data": "undo:evil-docx-1",
        },
    }))
    assert "no verifiable cryptographic docx undo proof" in bot.sent[-1][0].lower()

    # Submit Undo confirmation -> MUST receive zero DOCX download/update requests!
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 603,
            "callback_query": {
                "id": "cb-evil-docx-yes",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": "undoyes:evil-docx-1",
            },
        }))

    assert drive.get_media_calls == []
    assert drive.update_calls == []
    assert drive.delete_calls == []
    assert drive.get_calls == []
    assert drive.media_by_id["ARBITRARY_DOCX_ID"] == arb_docx_bytes
    assert "DOCX Undo verification failed" in bot.sent[-1][0]
    assert UndoStore(undo_path).get("evil-docx-1")["undone"] is False
    assert StateStore(state_path).get("rec-docx-evil")["status"] == "manual_reconciliation"


def test_scenario_f_legitimate_signed_docx_undo_backup_restore_roundtrip(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _FakeMediaDownload)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    orig_docx_bytes = _make_binary_docx_bytes(1, "5/12/2026")
    rec = Recording(
        meeting_id="m-docx-ok",
        meeting_uuid="u-docx-ok",
        topic="G10 Chemistry",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id="ZOOM_DOCX_OK",
        file_size=8,
        download_url="https://zoom.invalid/docxok",
        recording_type="shared_screen_with_speaker_view",
    )
    fname = build_drive_filename(rec, "G10", 1)
    drive = FakeDrive(
        metadata_by_id={
            "g10-i1": {
                "id": "g10-i1",
                "name": "G10_Part1.docx",
                "mimeType": DOCX_MIME,
                "parents": ["g10-p1"],
                "trashed": False,
            }
        },
        media_by_id={"g10-i1": orig_docx_bytes},
    )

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
        drive.metadata_by_id["VID_DOCX_OK"] = {
            "id": "VID_DOCX_OK",
            "name": json["name"],
            "size": "8",
            "webViewLink": "https://drive.google.com/file/d/VID_DOCX_OK/view",
            "trashed": False,
            "parents": list(json["parents"]),
            "appProperties": dict(json["appProperties"]),
            "createdTime": "2026-12-05T10:01:00+00:00",
        }
        return types.SimpleNamespace(status_code=200, headers={"Location": "https://upload.invalid/d1"}, text="")

    def fake_put(url, headers=None, data=None, timeout=None):
        return types.SimpleNamespace(status_code=200, headers={}, json=lambda: {"id": "VID_DOCX_OK"}, text="")

    bot = _telegram_bot()
    grade_folder = {"name": "IGCSE", "code": "G10", "token_file": undo_path.parent / "tok.json"}
    part_folder = {"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"}
    dest = {
        "grade": "G10", "part_number": 1, "session_number": 1, "within_part_session": 1,
        "folder_id": "g10-p1", "index_file_id": "g10-i1", "destination_key": "G10:P1",
    }

    with patch.object(drive_api, "_load_google_credentials", return_value=FakeCreds()), \
         patch.object(drive_api.requests, "post", side_effect=fake_post), \
         patch.object(drive_api.requests, "put", side_effect=fake_put):
        ok = upload_lifecycle.complete_destination(
            bot=bot, drive=drive, zoom=FakeZoom(), rec=rec,
            grade_folder=grade_folder, folder=part_folder, destination=dest,
            session_num=1, filename=fname,
            state_store=StateStore(state_path), undo=UndoStore(undo_path),
        )
    assert ok is True
    # Confirm DOCX actually got the hyperlink written before backup/wipe
    updated_doc = docx.Document(io.BytesIO(drive.media_by_id["g10-i1"]))
    assert "w:hyperlink" in updated_doc.tables[0].rows[1].cells[4]._tc.xml

    # Back up, wipe local state, and restore from backup ZIP
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 610,
        "message": {"from": {"id": 1001}, "chat": {"id": -100555666}, "text": "/backup"},
    }))
    backup_bytes, backup_name = bot.docs[-1]
    state_path.write_text("{}", encoding="utf-8")
    undo_path.write_text("[]", encoding="utf-8")

    bot.downloads["docx-ok-bak"] = backup_bytes
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 611,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "docx-ok-bak", "file_name": backup_name},
        },
    }))
    restored_entry = UndoStore(undo_path).recent()[0]
    entry_id = restored_entry["id"]
    assert isinstance(restored_entry.get("docx_undo_proof"), dict)

    # Reset call counters after upload phase to observe Undo phase requests precisely
    drive.get_media_calls.clear()
    drive.update_calls.clear()

    # Negative check: if live DOCX parent folder doesn't match configured folder -> zero download/update!
    drive.metadata_by_id["g10-i1"]["parents"] = ["other-folder"]
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 612,
            "callback_query": {
                "id": "cb-bad-parent",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": f"undoyes:{entry_id}",
            },
        }))
    assert drive.get_media_calls == []
    assert drive.update_calls == []
    assert UndoStore(undo_path).get(entry_id)["undone"] is False

    # Restore valid parent -> Undo succeeds, reverting DOCX link AND trashing owned video!
    drive.metadata_by_id["g10-i1"]["parents"] = ["g10-p1"]
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 613,
            "callback_query": {
                "id": "cb-docx-ok-yes",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": f"undoyes:{entry_id}",
            },
        }))

    reverted_doc = docx.Document(io.BytesIO(drive.media_by_id["g10-i1"]))
    assert "w:hyperlink" not in reverted_doc.tables[0].rows[1].cells[4]._tc.xml
    assert reverted_doc.tables[0].rows[1].cells[4].text == "Link"
    assert drive.metadata_by_id["VID_DOCX_OK"]["trashed"] is True
    assert UndoStore(undo_path).get(entry_id)["undone"] is True
    assert StateStore(state_path).get_destination("ZOOM_DOCX_OK", "G10:P1") is None


def test_scenario_g_forged_and_verified_terminal_action_status_reconciliation(e2e_env):
    state_path, undo_path = e2e_env
    bot = _telegram_bot()

    # 1 & 2. Imported forged drive_action_status="trashed" / "permanently_deleted" must never complete Undo or clear state
    for idx, forged_status in enumerate(("trashed", "permanently_deleted"), start=1):
        rec_key = f"rec-forged-{forged_status}"
        entry_id = f"u-forged-{idx}"
        live_state = json.dumps({rec_key: {"status": "uploaded"}}).encode("utf-8")
        # Pair forged status with NO ownership proof (and test absent Drive file 404 too)
        forged_zip = _make_signed_zip(
            live_state,
            json.dumps([{
                "id": entry_id,
                "at": "2026-12-06T01:00:00+00:00",
                "undone": False,
                "rec_key": rec_key,
                "folder_key": "1",
                "folder_name": "IGCSE",
                "destination_folder_id": "g10-p1",
                "session": 1,
                "video_name": "victim.mp4",
                "video_id": "VICTIM_MISSING_OR_ALIVE",
                "video_owned": True,
                "drive_action_status": forged_status,
                "docx_updated": False,
            }]).encode("utf-8"),
        )
        bot.downloads[f"forged-{idx}"] = forged_zip
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 700 + idx,
            "message": {
                "from": {"id": 1001},
                "chat": {"id": -100555666},
                "document": {"file_id": f"forged-{idx}", "file_name": f"forged_{forged_status}.zip"},
            },
        }))
        # Restore must have already wiped the unauthenticated status string!
        assert UndoStore(undo_path).get(entry_id).get("drive_action_status") is None

        drive = FakeDrive({})  # Even 404 in Drive cannot turn forged status into completion!
        with patch.object(undo_admin, "get_drive_service", return_value=drive):
            bot_runtime._dispatch_bot_command(bot, *bot.process_update({
                "update_id": 710 + idx,
                "callback_query": {
                    "id": f"cb-forged-{idx}",
                    "from": {"id": 1001},
                    "message": {"chat": {"id": -100555666}},
                    "data": f"undoyes:{entry_id}",
                },
            }))
        assert UndoStore(undo_path).get(entry_id)["undone"] is False
        assert StateStore(state_path).get(rec_key)["status"] == "manual_reconciliation"

        # 2b. Even if bypassed onto disk directly with forged status + NO valid ownership_proof / receipt:
        raw_entries = json.loads(undo_path.read_text(encoding="utf-8"))
        raw_entries[0]["drive_action_status"] = forged_status
        undo_path.write_text(json.dumps(raw_entries), encoding="utf-8")
        with patch.object(undo_admin, "get_drive_service", return_value=drive):
            bot_runtime._dispatch_bot_command(bot, *bot.process_update({
                "update_id": 720 + idx,
                "callback_query": {
                    "id": f"cb-direct-forged-{idx}",
                    "from": {"id": 1001},
                    "message": {"chat": {"id": -100555666}},
                    "data": f"undoyes:{entry_id}",
                },
            }))
        assert "verification failed" in bot.sent[-1][0].lower()
        assert UndoStore(undo_path).get(entry_id)["undone"] is False
        assert StateStore(state_path).get(rec_key)["status"] == "manual_reconciliation"

    # 3 & 4 & 5. Valid signed action receipt + ownership proof vs missing metadata / mismatching / matching live state
    proof = create_ownership_proof(
        file_id="VID_REC_1",
        operation_id="op-rec-1",
        destination_folder_id="g10-p1",
        created_at="2026-12-06T01:00:00+00:00",
    )
    entry_trashed = {
        "id": "u-valid-trashed",
        "at": "2026-12-06T01:00:00+00:00",
        "undone": False,
        "rec_key": "rec-valid-trashed",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 1,
        "video_name": "GMT20261206_G10_S1.mp4",
        "video_id": "VID_REC_1",
        "video_owned": True,
        "ownership": "created_by_this_operation",
        "operation_id": "op-rec-1",
        "ownership_proof": proof,
        "drive_action_status": "trashed",
        "drive_action_at": "2026-12-06T01:05:00+00:00",
        "docx_updated": False,
    }
    entry_trashed["drive_action_receipt"] = create_drive_action_receipt(
        entry=entry_trashed,
        action_status="trashed",
        issued_at="2026-12-06T01:05:00+00:00",
    )

    valid_trashed_zip = _make_signed_zip(
        json.dumps({"rec-valid-trashed": {"status": "uploaded", "_destinations": {"G10:P1": {"status": "verified"}}}}).encode("utf-8"),
        json.dumps([entry_trashed]).encode("utf-8"),
    )
    bot.downloads["valid-trashed-bak"] = valid_trashed_zip
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 730,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "valid-trashed-bak", "file_name": "valid_trashed.zip"},
        },
    }))
    assert UndoStore(undo_path).get("u-valid-trashed")["drive_action_status"] == "trashed"

    # Case 4a: Missing Drive metadata (HTTP 500) -> Fail closed!
    err_drive = FakeDrive({})
    err_drive.get_error = _http_error(500, "backendError")
    with patch.object(undo_admin, "get_drive_service", return_value=err_drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 731,
            "callback_query": {
                "id": "cb-err-meta",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": "undoyes:u-valid-trashed",
            },
        }))
    assert UndoStore(undo_path).get("u-valid-trashed")["undone"] is False
    assert StateStore(state_path).get_destination("rec-valid-trashed", "G10:P1") is not None

    # Case 5: Matching live state (trashed=True + matching appProperties/parents) -> Permitted without duplicate update!
    ok_drive = FakeDrive({
        "VID_REC_1": {
            "id": "VID_REC_1",
            "trashed": True,
            "parents": ["g10-p1"],
            "appProperties": build_drive_app_properties("op-rec-1", "g10-p1"),
        }
    })
    with patch.object(undo_admin, "get_drive_service", return_value=ok_drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 732,
            "callback_query": {
                "id": "cb-ok-meta",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": "undoyes:u-valid-trashed",
            },
        }))
    assert ok_drive.update_calls == []
    assert ok_drive.delete_calls == []
    assert UndoStore(undo_path).get("u-valid-trashed")["undone"] is True
    assert StateStore(state_path).get_destination("rec-valid-trashed", "G10:P1") is None

    # Case 5b: Valid signed permanently_deleted receipt + Drive 404 -> Reconciliation permitted (0 delete calls)
    proof_del = create_ownership_proof(
        file_id="VID_DEL_1",
        operation_id="op-del-rec-1",
        destination_folder_id="g10-p1",
        created_at="2026-12-06T01:00:00+00:00",
    )
    entry_del = {
        "id": "u-valid-del",
        "at": "2026-12-06T01:00:00+00:00",
        "undone": False,
        "rec_key": "rec-valid-del",
        "state_destination": "G10:P1",
        "folder_key": "1",
        "folder_name": "IGCSE",
        "destination_folder_id": "g10-p1",
        "session": 2,
        "video_name": "GMT20261206_G10_S2.mp4",
        "video_id": "VID_DEL_1",
        "video_owned": True,
        "ownership": "created_by_this_operation",
        "operation_id": "op-del-rec-1",
        "ownership_proof": proof_del,
        "drive_action_status": "permanently_deleted",
        "drive_action_at": "2026-12-06T01:06:00+00:00",
        "docx_updated": False,
    }
    entry_del["drive_action_receipt"] = create_drive_action_receipt(
        entry=entry_del,
        action_status="permanently_deleted",
        issued_at="2026-12-06T01:06:00+00:00",
    )
    valid_del_zip = _make_signed_zip(
        json.dumps({"rec-valid-del": {"status": "uploaded", "_destinations": {"G10:P1": {"status": "verified"}}}}).encode("utf-8"),
        json.dumps([entry_del]).encode("utf-8"),
    )
    bot.downloads["valid-del-bak"] = valid_del_zip
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 733,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "valid-del-bak", "file_name": "valid_del.zip"},
        },
    }))
    drive_404 = FakeDrive({})
    with patch.object(undo_admin, "get_drive_service", return_value=drive_404):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 734,
            "callback_query": {
                "id": "cb-ok-del-rec",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": "undoyes:u-valid-del",
            },
        }))
    assert drive_404.delete_calls == []
    assert UndoStore(undo_path).get("u-valid-del")["undone"] is True
    assert StateStore(state_path).get_destination("rec-valid-del", "G10:P1") is None


def test_scenario_h_incomplete_docx_snapshot_and_subsequent_cell_edit_protection(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _FakeMediaDownload)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    orig_docx = _make_binary_docx_bytes(1, "5/12/2026")
    drive = FakeDrive(
        metadata_by_id={
            "g10-i1": {
                "id": "g10-i1",
                "name": "G10_Part1.docx",
                "mimeType": DOCX_MIME,
                "parents": ["g10-p1"],
                "trashed": False,
            }
        },
        media_by_id={"g10-i1": orig_docx},
    )
    bot = _telegram_bot()

    # Part 1: Incomplete operation containing ONLY Stage 1 pre-write snapshot (NO Stage 2 completion receipt)
    snap_xml = ['<w:p><w:r><w:t>Link</w:t></w:r></w:p>']
    snap_proof = create_docx_undo_proof(
        index_file_id="g10-i1",
        destination_folder_id="g10-p1",
        operation_id="op-inc-e2e",
        session_number=1,
        row_label="table 1, row 2",
        link="https://drive.google.com/file/d/VID_INC/view",
        original_cell_xml=snap_xml,
        created_at="2026-12-06T01:00:00+00:00",
    )
    inc_zip = _make_signed_zip(
        json.dumps({"rec-inc-e2e": {"status": "index_pending"}}).encode("utf-8"),
        json.dumps([{
            "id": "u-inc-e2e",
            "at": "2026-12-06T01:00:00+00:00",
            "undone": False,
            "rec_key": "rec-inc-e2e",
            "folder_key": "1",
            "folder_name": "IGCSE",
            "grade": "G10",
            "part_number": 1,
            "destination_folder_id": "g10-p1",
            "session": 1,
            "video_name": "GMT20261205_G10_S1.mp4",
            "link": "https://drive.google.com/file/d/VID_INC/view",
            "docx_updated": True,
            "docx_id": "g10-i1",
            "docx_name": "G10_Part1.docx",
            "docx_row_label": "table 1, row 2",
            "original_cell_xml": snap_xml,
            "docx_undo_proof": snap_proof,
        }]).encode("utf-8"),
    )
    bot.downloads["inc-zip"] = inc_zip
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 800,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "inc-zip", "file_name": "incomplete.zip"},
        },
    }))
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 801,
            "callback_query": {
                "id": "cb-inc-yes",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": "undoyes:u-inc-e2e",
            },
        }))
    assert drive.get_media_calls == []
    assert drive.update_calls == []
    assert UndoStore(undo_path).get("u-inc-e2e")["undone"] is False

    # Part 2: Complete legitimate upload + DOCX update, then person edits cell before Undo
    rec = Recording(
        meeting_id="m-h",
        meeting_uuid="u-h",
        topic="G10 Chemistry",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id="ZOOM_H",
        file_size=8,
        download_url="https://zoom.invalid/h",
        recording_type="shared_screen_with_speaker_view",
    )
    fname = build_drive_filename(rec, "G10", 1)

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
        drive.metadata_by_id["VID_H"] = {
            "id": "VID_H",
            "name": json["name"],
            "size": "8",
            "webViewLink": "https://drive.google.com/file/d/VID_H/view",
            "trashed": False,
            "parents": list(json["parents"]),
            "appProperties": dict(json["appProperties"]),
        }
        return types.SimpleNamespace(status_code=200, headers={"Location": "https://upload.invalid/h"}, text="")

    def fake_put(url, headers=None, data=None, timeout=None):
        return types.SimpleNamespace(status_code=200, headers={}, json=lambda: {"id": "VID_H"}, text="")

    state_path.write_text("{}", encoding="utf-8")
    undo_path.write_text("[]", encoding="utf-8")
    with patch.object(drive_api, "_load_google_credentials", return_value=FakeCreds()), \
         patch.object(drive_api.requests, "post", side_effect=fake_post), \
         patch.object(drive_api.requests, "put", side_effect=fake_put):
        assert upload_lifecycle.complete_destination(
            bot=bot, drive=drive, zoom=FakeZoom(), rec=rec,
            grade_folder={"name": "IGCSE", "code": "G10"},
            folder={"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"},
            destination={
                "grade": "G10", "part_number": 1, "session_number": 1, "within_part_session": 1,
                "folder_id": "g10-p1", "index_file_id": "g10-i1", "destination_key": "G10:P1",
            },
            session_num=1, filename=fname,
            state_store=StateStore(state_path), undo=UndoStore(undo_path),
        ) is True

    # Simulate human editing the cell after bot updated DOCX
    human_doc = docx.Document(io.BytesIO(drive.media_by_id["g10-i1"]))
    human_doc.tables[0].rows[1].cells[4].add_paragraph("Teacher addendum")
    hb = io.BytesIO()
    human_doc.save(hb)
    edited_bytes = hb.getvalue()
    drive.media_by_id["g10-i1"] = edited_bytes
    drive.update_calls.clear()

    entry_id = UndoStore(undo_path).recent()[0]["id"]
    with patch.object(undo_admin, "get_drive_service", return_value=drive):
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 802,
            "callback_query": {
                "id": "cb-human-edit",
                "from": {"id": 1001},
                "message": {"chat": {"id": -100555666}},
                "data": f"undoyes:{entry_id}",
            },
        }))

    assert drive.update_calls == []
    assert drive.media_by_id["g10-i1"] == edited_bytes
    assert drive.metadata_by_id["VID_H"]["trashed"] is False
    assert UndoStore(undo_path).get(entry_id)["undone"] is False


def test_scenario_i_authenticated_backup_manifest_and_processed_state_revalidation(e2e_env, monkeypatch):
    state_path, undo_path = e2e_env
    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _FakeMediaDownload)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    bot = _telegram_bot()
    StateStore(state_path).mark("live-rec", "uploaded", topic="Original")
    UndoStore(undo_path).add({"rec_key": "live-rec", "video_id": "V_ORIG"})

    # 1. Valid /backup -> signed manifest works; tampered processed.json or undo_history.json is rejected!
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 900,
        "message": {"from": {"id": 1001}, "chat": {"id": -100555666}, "text": "/backup"},
    }))
    signed_zip, signed_name = bot.docs[-1]
    with zipfile.ZipFile(io.BytesIO(signed_zip), "r") as zf:
        s_bytes = zf.read(EXPECTED_STATE_FILENAME)
        u_bytes = zf.read(EXPECTED_UNDO_FILENAME)
        m_bytes = zf.read(EXPECTED_MANIFEST_FILENAME)

    for label, mod_zip in (
        ("mod-state", _make_zip([
            (EXPECTED_STATE_FILENAME, b'{"evil-hide":{"status":"uploaded"}}'),
            (EXPECTED_UNDO_FILENAME, u_bytes),
            (EXPECTED_MANIFEST_FILENAME, m_bytes),
        ])),
        ("mod-undo", _make_zip([
            (EXPECTED_STATE_FILENAME, s_bytes),
            (EXPECTED_UNDO_FILENAME, b"[]"),
            (EXPECTED_MANIFEST_FILENAME, m_bytes),
        ])),
    ):
        bot.downloads[label] = mod_zip
        bot_runtime._dispatch_bot_command(bot, *bot.process_update({
            "update_id": 901,
            "message": {
                "from": {"id": 1001},
                "chat": {"id": -100555666},
                "document": {"file_id": label, "file_name": f"{label}.zip"},
            },
        }))
        assert "Restore rejected" in bot.sent[-1][0]
        assert StateStore(state_path).get("evil-hide") is None
        assert StateStore(state_path).get("live-rec")["status"] == "uploaded"

    # 2. Missing manifest -> rejected via /restore; legacy mode prevents forged 'uploaded'/'verified' hiding/bypass!
    unsigned_attack_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, json.dumps({
            "REC_HIDE": {"status": "uploaded"},
            "REC_FAKE_VER": {
                "_expected_grades": ["G10"],
                "_destinations": {"G10:P1": {"status": "verified", "session_number": 1, "part_number": 1, "drive_file_id": "MISSING_DRV"}},
            },
        }).encode("utf-8")),
        (EXPECTED_UNDO_FILENAME, b"[]"),
    ])
    bot.downloads["unsigned"] = unsigned_attack_zip
    bot_runtime._dispatch_bot_command(bot, *bot.process_update({
        "update_id": 902,
        "message": {
            "from": {"id": 1001},
            "chat": {"id": -100555666},
            "document": {"file_id": "unsigned", "file_name": "unsigned.zip"},
        },
    }))
    assert "Restore rejected" in bot.sent[-1][0]

    legacy_res = restore_backup_archive(unsigned_attack_zip, state_path, undo_path, allow_legacy_unsigned=True)
    assert legacy_res.ok is True
    st = StateStore(state_path)
    assert st.should_hide("REC_HIDE") is False  # Forged 'uploaded' cannot silently hide recording!
    assert st.should_hide("REC_FAKE_VER") is False

    # Forged destination status cannot bypass live Drive + index verification in complete_destination!
    rec_fake = Recording(
        meeting_id="m-f", meeting_uuid="u-f", topic="G10 Chem", host_email="h@x",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc), duration_min=30,
        file_id="REC_FAKE_VER", file_size=8, download_url="https://zoom.invalid/f",
        recording_type="shared_screen_with_speaker_view",
    )
    fname_fake = build_drive_filename(rec_fake, "G10", 1)
    assert upload_lifecycle.complete_destination(
        bot=bot, drive=FakeDrive({}), zoom=object(), rec=rec_fake,
        grade_folder={"name": "IGCSE", "code": "G10"},
        folder={"name": "IGCSE — Part 1", "code": "G10", "id": "g10-p1", "index_file_id": "g10-i1"},
        destination={"grade": "G10", "part_number": 1, "session_number": 1, "within_part_session": 1, "folder_id": "g10-p1", "index_file_id": "g10-i1", "destination_key": "G10:P1"},
        session_num=1, filename=fname_fake, state_store=st, undo=UndoStore(undo_path),
    ) is False
    assert st.get_destination("REC_FAKE_VER", "G10:P1")["status"] == "failed"

    # 3. Valid restored state with matching live Drive video + ownership_proof + binary DOCX link -> recognized as complete!
    import docx_updater as _docx_upd

    op_ok = "op-e2e-reval-ok"
    proof_ok = create_ownership_proof(
        file_id="VID_REVAL_OK",
        operation_id=op_ok,
        destination_folder_id="g10-p1",
        created_at="2026-12-05T10:00:00+00:00",
    )
    ok_drive = FakeDrive(
        metadata_by_id={
            "VID_REVAL_OK": {
                "id": "VID_REVAL_OK",
                "name": fname_fake,
                "size": "8",
                "webViewLink": "https://drive.google.com/file/d/VID_REVAL_OK/view",
                "trashed": False,
                "parents": ["g10-p1"],
                "appProperties": build_drive_app_properties(op_ok, "g10-p1"),
            },
            "g10-i1": {
                "id": "g10-i1",
                "name": "G10_Part1.docx",
                "mimeType": DOCX_MIME,
                "parents": ["g10-p1"],
                "trashed": False,
            },
        },
        media_by_id={"g10-i1": _make_binary_docx_bytes(1, "5/12/2026")},
    )
    _docx_upd.update_docx_in_drive(
        ok_drive, "g10-p1", rec_fake, "https://drive.google.com/file/d/VID_REVAL_OK/view", 1, index_file_id="g10-i1"
    )
    valid_reval_zip = _make_signed_zip(
        json.dumps({
            "REC_FAKE_VER": {
                "status": "uploaded",
                "_expected_grades": ["G10"],
                "_destinations": {
                    "G10:P1": {
                        "status": "verified",
                        "session_number": 1,
                        "part_number": 1,
                        "destination_folder_id": "g10-p1",
                        "index_file_id": "g10-i1",
                        "drive_file_id": "VID_REVAL_OK",
                        "web_view_link": "https://drive.google.com/file/d/VID_REVAL_OK/view",
                        "video_owned": True,
                        "ownership_proof": proof_ok,
                    }
                },
            }
        }).encode("utf-8"),
        b"[]",
    )
    assert restore_backup_archive(valid_reval_zip, state_path, undo_path).ok is True
    st_restored = StateStore(state_path)
    # Signed restore MUST still enter needs_revalidation and NEVER hide before live /run verification!
    assert st_restored.get("REC_FAKE_VER")["status"] == "needs_revalidation"
    assert st_restored.get_destination("REC_FAKE_VER", "G10:P1")["status"] == "needs_revalidation"
    assert st_restored.should_hide("REC_FAKE_VER") is False

    import standard_upload
    from models import ApprovalDecision

    # 3a. /run (run_pipeline) includes restored signed entry and revalidates live Drive + DOCX without duplicate upload!
    fake_zoom = types.SimpleNamespace(iter_recordings=lambda *_a, **_kw: [rec_fake])
    bot.get_user_decision = lambda req: ApprovalDecision("upload", "1")
    with patch.object(standard_upload, "ZoomClient", return_value=fake_zoom), \
         patch.object(standard_upload, "get_drive_service", return_value=ok_drive), \
         patch.object(upload_lifecycle, "upload_recording", side_effect=AssertionError("must not duplicate video upload")):
        uploaded, skipped, failed = standard_upload.run_pipeline(bot, 7)
    assert (uploaded, skipped, failed) == (1, 0, 0)
    st_after = StateStore(state_path)
    assert st_after.get_destination("REC_FAKE_VER", "G10:P1")["status"] == "verified"
    assert st_after.should_hide("REC_FAKE_VER") is True

    # 3b. Signed restore where DOCX link is missing in live Drive -> /run repairs DOCX without re-uploading video!
    missing_link_drive = FakeDrive(
        metadata_by_id={
            "VID_REVAL_OK": dict(ok_drive.metadata_by_id["VID_REVAL_OK"]),
            "g10-i1": dict(ok_drive.metadata_by_id["g10-i1"]),
        },
        media_by_id={"g10-i1": _make_binary_docx_bytes(1, "5/12/2026")},
    )
    assert restore_backup_archive(valid_reval_zip, state_path, undo_path).ok is True
    assert StateStore(state_path).should_hide("REC_FAKE_VER") is False
    with patch.object(standard_upload, "ZoomClient", return_value=fake_zoom), \
         patch.object(standard_upload, "get_drive_service", return_value=missing_link_drive), \
         patch.object(upload_lifecycle, "upload_recording", side_effect=AssertionError("must not duplicate video upload")):
        uploaded, skipped, failed = standard_upload.run_pipeline(bot, 7)
    assert (uploaded, skipped, failed) == (1, 0, 0)
    assert len(missing_link_drive.update_calls) == 1
    assert StateStore(state_path).get_destination("REC_FAKE_VER", "G10:P1")["status"] == "verified"

    # 3c. Negative revalidation cases after signed restore: missing/trashed video, wrong parent, tampered proof -> fail closed!
    for bad_label, omit_video, bad_meta_override, tamper_proof in (
        ("missing_video", True, {}, False),
        ("trashed_video", False, {"trashed": True}, False),
        ("wrong_folder", False, {"parents": ["WRONG_FOLDER"]}, False),
        ("tampered_proof", False, {}, True),
    ):
        meta_map = {"g10-i1": dict(ok_drive.metadata_by_id["g10-i1"])}
        if not omit_video:
            meta_map["VID_REVAL_OK"] = {**ok_drive.metadata_by_id["VID_REVAL_OK"], **bad_meta_override}
        bad_drive = FakeDrive(
            metadata_by_id=meta_map,
            media_by_id={"g10-i1": _make_binary_docx_bytes(1, "5/12/2026")},
        )
        zip_to_test = valid_reval_zip
        if tamper_proof:
            bad_proof = dict(proof_ok, operation_id="op-tampered")
            zip_to_test = _make_signed_zip(
                json.dumps({
                    "REC_FAKE_VER": {
                        "status": "uploaded",
                        "_expected_grades": ["G10"],
                        "_destinations": {
                            "G10:P1": {
                                "status": "verified",
                                "session_number": 1,
                                "part_number": 1,
                                "destination_folder_id": "g10-p1",
                                "index_file_id": "g10-i1",
                                "drive_file_id": "VID_REVAL_OK",
                                "web_view_link": "https://drive.google.com/file/d/VID_REVAL_OK/view",
                                "video_owned": True,
                                "ownership_proof": bad_proof,
                            }
                        },
                    }
                }).encode("utf-8"),
                b"[]",
            )
        assert restore_backup_archive(zip_to_test, state_path, undo_path).ok is True, bad_label
        assert StateStore(state_path).should_hide("REC_FAKE_VER") is False
        with patch.object(standard_upload, "ZoomClient", return_value=fake_zoom), \
             patch.object(standard_upload, "get_drive_service", return_value=bad_drive):
            u, s, f = standard_upload.run_pipeline(bot, 7)
        assert (u, s, f) == (0, 0, 1), bad_label
        st_bad = StateStore(state_path)
        assert st_bad.get_destination("REC_FAKE_VER", "G10:P1")["status"] == "failed", bad_label
        assert st_bad.should_hide("REC_FAKE_VER") is False, bad_label


def test_legacy_restored_records_migrate_or_block_auto_reupload_in_run(e2e_env, monkeypatch):
    import docx_updater as _docx_upd
    import multi_upload
    import routing
    import standard_upload
    from models import ApprovalDecision

    state_path, undo_path = e2e_env
    monkeypatch.setattr(ghttp, "MediaIoBaseDownload", _FakeMediaDownload)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {"G10": {"1": {"folder_id": "g10-p1", "index_file_id": "g10-i1"}}},
    )

    rec_mig = Recording(
        meeting_id="m-mig", meeting_uuid="u-mig", topic="G10 Waves Legacy", host_email="h@x",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc), duration_min=40,
        file_id="REC_LEG_MIG", file_size=8, download_url="https://zoom.invalid/mig",
        recording_type="shared_screen_with_speaker_view",
    )
    rec_inc = Recording(
        meeting_id="m-inc", meeting_uuid="u-inc", topic="G10 Incomplete Legacy", host_email="h@x",
        start_time=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc), duration_min=40,
        file_id="REC_LEG_INC", file_size=8, download_url="https://zoom.invalid/inc",
        recording_type="shared_screen_with_speaker_view",
    )
    mig_filename = build_drive_filename(rec_mig, "G10", 5)

    # 1. Migratable legacy top-level record (no _destinations, no ownership_proof)
    legacy_zip = _make_zip([
        (EXPECTED_STATE_FILENAME, json.dumps({
            "REC_LEG_MIG": {
                "status": "uploaded",
                "folder": "IGCSE",
                "session_number": 5,
                "drive_file_id": "VID_LEGACY_5",
                "topic": "G10 Waves Legacy",
            },
            "REC_LEG_INC": {
                "status": "uploaded",
                "folder": "IGCSE",
                "topic": "G10 Incomplete Legacy",
            },
        }).encode("utf-8")),
        (EXPECTED_UNDO_FILENAME, b"[]"),
    ])
    res_legacy = restore_backup_archive(legacy_zip, state_path, undo_path, allow_legacy_unsigned=True)
    assert res_legacy.ok is True

    st = StateStore(state_path)
    assert st.should_hide("REC_LEG_MIG") is False
    assert st.should_hide("REC_LEG_INC") is False
    assert st.requires_manual_reconciliation("REC_LEG_MIG") is False
    assert st.requires_manual_reconciliation("REC_LEG_INC") is True

    mig_dest = st.get_destination("REC_LEG_MIG", "G10:P1")
    assert mig_dest is not None
    assert mig_dest["status"] == "needs_revalidation"
    assert mig_dest["session_number"] == 5
    assert mig_dest["drive_file_id"] == "VID_LEGACY_5"
    assert mig_dest["video_owned"] is False
    assert mig_dest.get("ownership_proof") is None
    assert routing.retry_session_for_grade(st, "REC_LEG_MIG", "G10") == 5
    with pytest.raises(routing.RoutingConfigurationError, match="manual reconciliation"):
        routing.retry_session_for_grade(st, "REC_LEG_INC", "G10")

    # /run revalidates REC_LEG_MIG (using preserved session 5 & drive_file_id without duplicate upload or invented ownership)
    bot = _telegram_bot()
    bot.get_user_decision = lambda req: ApprovalDecision("upload", "1")
    live_drive = FakeDrive(
        metadata_by_id={
            "VID_LEGACY_5": {
                "id": "VID_LEGACY_5",
                "name": mig_filename,
                "size": "8",
                "webViewLink": "https://drive.google.com/file/d/VID_LEGACY_5/view",
                "trashed": False,
                "parents": ["g10-p1"],
            },
            "g10-i1": {
                "id": "g10-i1",
                "name": "G10_Part1.docx",
                "mimeType": DOCX_MIME,
                "parents": ["g10-p1"],
                "trashed": False,
            },
        },
        media_by_id={"g10-i1": _make_binary_docx_bytes(5, "5/12/2026")},
    )
    _docx_upd.update_docx_in_drive(
        live_drive, "g10-p1", rec_mig, "https://drive.google.com/file/d/VID_LEGACY_5/view", 5, index_file_id="g10-i1"
    )

    with patch.object(standard_upload, "ZoomClient", return_value=types.SimpleNamespace(iter_recordings=lambda *_a, **_kw: [rec_mig])), \
         patch.object(standard_upload, "get_drive_service", return_value=live_drive), \
         patch.object(upload_lifecycle, "upload_recording", side_effect=AssertionError("must not upload duplicate copy")):
        uploaded, skipped, failed = standard_upload.run_pipeline(bot, 7)
    assert (uploaded, skipped, failed) == (1, 0, 0)
    st_after_mig = StateStore(state_path)
    verified_dest = st_after_mig.get_destination("REC_LEG_MIG", "G10:P1")
    assert verified_dest["status"] == "verified"
    assert verified_dest["video_owned"] is False
    assert verified_dest.get("ownership_proof") is None

    # /run refuses automatic upload/decision for incomplete legacy record REC_LEG_INC and preserves manual_reconciliation
    bot_inc = _telegram_bot()
    bot_inc.get_user_decision = lambda _req: (_ for _ in ()).throw(AssertionError("must not prompt for auto-upload"))
    with patch.object(standard_upload, "ZoomClient", return_value=types.SimpleNamespace(iter_recordings=lambda *_a, **_kw: [rec_inc])), \
         patch.object(standard_upload, "get_drive_service", side_effect=AssertionError("must not touch Drive")), \
         patch.object(upload_lifecycle, "complete_destination", side_effect=AssertionError("must not enter upload lifecycle")):
        u_inc, s_inc, f_inc = standard_upload.run_pipeline(bot_inc, 7)
    assert (u_inc, s_inc, f_inc) == (0, 0, 1)
    assert any("Manual reconciliation required" in text for text, _ in bot_inc.sent)
    assert StateStore(state_path).get("REC_LEG_INC")["status"] == "manual_reconciliation"

    # /multi also blocks automatic re-upload for manual_reconciliation records
    bot_inc._multi_state = {
        "phase": "folder",
        "selected_rec": rec_inc,
        "selected_folders": {"1"},
        "msg_id": 1,
        "dry_run": False,
    }
    multi_upload._handle_multi_upload(bot_inc)
    assert any("Manual reconciliation required" in text for text, _ in bot_inc.sent)
    assert StateStore(state_path).get("REC_LEG_INC")["status"] == "manual_reconciliation"

    # /status displays Manual reconciliation count clearly
    undo_admin._handle_status(bot_inc)
    assert "Manual reconciliation: <b>1</b>" in bot_inc.sent[-1][0]

    # Signed backup with migratable legacy record whose Drive video is missing fails closed in /run without re-uploading!
    signed_mig_zip = _make_signed_zip(
        json.dumps({
            "REC_LEG_MIG": {
                "status": "uploaded",
                "folder": "IGCSE",
                "session_number": 5,
                "drive_file_id": "VID_LEGACY_MISSING",
                "topic": "G10 Waves Legacy",
            }
        }).encode("utf-8"),
        b"[]",
    )
    assert restore_backup_archive(signed_mig_zip, state_path, undo_path).ok is True
    missing_vid_drive = FakeDrive(
        metadata_by_id={"g10-i1": dict(live_drive.metadata_by_id["g10-i1"])},
        media_by_id={"g10-i1": _make_binary_docx_bytes(5, "5/12/2026")},
    )
    with patch.object(standard_upload, "ZoomClient", return_value=types.SimpleNamespace(iter_recordings=lambda *_a, **_kw: [rec_mig])), \
         patch.object(standard_upload, "get_drive_service", return_value=missing_vid_drive), \
         patch.object(upload_lifecycle, "upload_recording", side_effect=AssertionError("must not upload second video")):
        u_m, s_m, f_m = standard_upload.run_pipeline(bot, 7)
    assert (u_m, s_m, f_m) == (0, 0, 1)
    assert StateStore(state_path).get_destination("REC_LEG_MIG", "G10:P1")["status"] == "failed"
    assert StateStore(state_path).should_hide("REC_LEG_MIG") is False
