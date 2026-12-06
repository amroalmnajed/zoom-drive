"""Targeted offline unit tests for error paths and low-coverage production modules."""
from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot_runtime
import config
import drive_api
import error_handler
import standard_upload
import telegram_bot
import undo_admin
import zoom_api
from error_handler import ErrorCategory
from models import ApprovalDecision, Recording, ZoomError
from state import StateStore
from telegram_bot import TelegramBot


def _http_error(status: int, content: bytes = b"{}") -> HttpError:
    resp = types.SimpleNamespace(status=status, reason="err")
    return HttpError(resp, content)


def _rec(file_id: str = "r1", topic: str = "G10 Algebra", size: int = 10 * 1024 * 1024) -> Recording:
    return Recording(
        meeting_id="m1",
        meeting_uuid="u1",
        topic=topic,
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id=file_id,
        file_size=size,
        download_url="https://zoom.invalid/video.mp4",
        recording_type="shared_screen_with_speaker_view",
    )


# --------------------------------------------------------------------------- #
# error_handler.py
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("message", "expected_cat"),
    [
        ("Zoom auth token 401 expired", ErrorCategory.ZOOM),
        ("Zoom download stream failed", ErrorCategory.ZOOM),
        ("Zoom API failure", ErrorCategory.ZOOM),
        ("Google Drive storage quota exceeded", ErrorCategory.DRIVE),
        ("Drive 404 folder not found", ErrorCategory.DRIVE),
        ("Google Drive permission denied", ErrorCategory.DRIVE),
        ("Drive upload timeout", ErrorCategory.DRIVE),
        ("Google Drive failure", ErrorCategory.DRIVE),
        ("Telegram token error", ErrorCategory.TELEGRAM),
        ("Telegram chat blocked", ErrorCategory.TELEGRAM),
        ("Telegram API failure", ErrorCategory.TELEGRAM),
        ("python-docx corruption", ErrorCategory.DOCX),
        ("Connection timeout occurred", ErrorCategory.NETWORK),
        ("Missing environment config", ErrorCategory.CONFIGURATION),
        ("Something bizarre", ErrorCategory.UNKNOWN),
    ],
)
def test_error_handler_categorize_format_and_log(message: str, expected_cat: str):
    cat, fix = error_handler.categorize_error(RuntimeError(message), {})
    assert cat == expected_cat
    assert fix
    formatted = error_handler.format_error_notification(
        RuntimeError(message),
        {"recording_id": "rec1", "topic": "G10", "folder": "IGCSE", "session_num": 5, "filename": "f.mp4"},
    )
    assert expected_cat in formatted
    assert "rec1" in formatted
    error_handler.log_error_with_traceback(RuntimeError(message), {"recording_id": "rec1"})


# --------------------------------------------------------------------------- #
# zoom_api.py
# --------------------------------------------------------------------------- #

def test_zoom_client_token_request_iter_and_error_paths(monkeypatch):
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "acc")
    monkeypatch.setattr(config, "ZOOM_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "ZOOM_CLIENT_SECRET", "csec")
    monkeypatch.setattr(config, "ZOOM_USER_ID", "user@example.com")
    monkeypatch.setattr(config, "MAX_RETRIES", 2)
    monkeypatch.setattr(zoom_api, "backoff_sleep", lambda *_args, **_kwargs: None)

    client = zoom_api.ZoomClient()
    client._rate_limiter = zoom_api.RateLimiter(calls_per_second=1000.0)
    client._rate_limiter.wait()

    # Token fetch retries 429 then succeeds
    token_resps = [
        types.SimpleNamespace(status_code=429, text="rate"),
        types.SimpleNamespace(status_code=200, json=lambda: {"access_token": "tok1", "expires_in": 3600}),
    ]
    with patch.object(client._session, "post", side_effect=token_resps):
        assert client._get_token() == "tok1"

    # Token 401 rejected immediately
    client._token = None
    with patch.object(client._session, "post", return_value=types.SimpleNamespace(status_code=401, text="bad")):
        with pytest.raises(ZoomError, match="rejected credentials"):
            client._get_token()

    # Token network error exhaustion
    with patch.object(client._session, "post", side_effect=requests.ConnectionError("net down")):
        with pytest.raises(ZoomError, match="Network error while requesting Zoom token"):
            client._get_token()

    # _request handles 401 refresh once, 500 retry, and 404 immediate error
    client._token = "tok1"
    client._expires_at = 10**12
    req_resps = [
        types.SimpleNamespace(status_code=401, text="unauth", close=lambda: None),
        types.SimpleNamespace(status_code=500, text="srv", close=lambda: None),
        types.SimpleNamespace(status_code=200, json=lambda: {"ok": True}, close=lambda: None),
    ]
    with patch.object(client, "_fetch_token", side_effect=lambda: setattr(client, "_token", "tok2")), \
         patch.object(client._session, "request", side_effect=req_resps):
        resp = client._request("GET", "https://zoom.invalid/api")
        assert resp.status_code == 200

    with patch.object(client._session, "request", return_value=types.SimpleNamespace(status_code=404, text="missing", close=lambda: None)):
        with pytest.raises(ZoomError, match="HTTP 404"):
            client._request("GET", "https://zoom.invalid/api")

    # iter_recordings + _meeting_to_recording + participants + get_content_length
    page1 = {
        "meetings": [
            {
                "id": 111,
                "uuid": "uuid-1",
                "topic": "G10 Lesson",
                "host_email": "h@example.com",
                "start_time": "2026-12-05T10:00:00Z",
                "recording_files": [
                    {"file_type": "TXT", "status": "completed", "download_url": "https://zoom.invalid/txt"},
                    {"id": "f-small", "file_type": "MP4", "recording_type": "gallery_view", "file_size": 100, "download_url": "https://zoom.invalid/small"},
                    {"id": "f-pref", "file_type": "MP4", "recording_type": "shared_screen_with_speaker_view", "recording_start": "2026-12-05T10:00:00Z", "recording_end": "2026-12-05T10:45:00Z", "file_size": 200, "download_url": "https://zoom.invalid/pref"},
                ],
            },
            {
                "id": 222,
                "uuid": "uuid-2",
                "topic": "No MP4",
                "recording_files": [],
            },
        ],
        "next_page_token": "",
    }
    with patch.object(
        client,
        "_request",
        side_effect=[
            types.SimpleNamespace(json=lambda: page1),
            types.SimpleNamespace(json=lambda: {"participants": [{"email": "a@example.com"}, {"name": "Student B"}]}),
            types.SimpleNamespace(json=lambda: {"meetings": []}),
        ],
    ):
        recs = list(client.iter_recordings(1, fetch_participants=True))
    assert len(recs) == 1
    assert recs[0].file_id == "f-pref"
    assert recs[0].duration_min == 45.0
    assert recs[0].participants == ["a@example.com", "Student B"]

    # Participant fetch failure degrades safely to []
    with patch.object(client, "_request", side_effect=RuntimeError("boom")):
        assert client.get_meeting_participants("uuid-x") == []

    # get_content_length success & missing header failure
    with patch.object(client, "open_download", return_value=types.SimpleNamespace(headers={"Content-Length": "4096"}, close=lambda: None)):
        assert client.get_content_length("https://zoom.invalid/v") == 4096
    with patch.object(client, "open_download", return_value=types.SimpleNamespace(headers={}, close=lambda: None)):
        with pytest.raises(ZoomError, match="Cannot determine recording size"):
            client.get_content_length("https://zoom.invalid/v")


# --------------------------------------------------------------------------- #
# standard_upload.py
# --------------------------------------------------------------------------- #

def test_standard_upload_metadata_thumbnail_and_pipeline_paths(tmp_path: Path, monkeypatch):
    state_file = tmp_path / "processed.json"
    undo_file = tmp_path / "undo_history.json"
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", state_file)
    monkeypatch.setattr(config, "UNDO_FILE", undo_file)
    monkeypatch.setattr(config, "ENABLE_VIDEO_METADATA", False)
    monkeypatch.setattr(config, "ENABLE_THUMBNAILS", False)
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {
            "G9": {"1": {"folder_id": "g9f1", "index_file_id": "g9i1"}},
            "G10": {"1": {"folder_id": "g10f1", "index_file_id": "g10i1"}},
        },
    )

    # extract_video_metadata & generate_thumbnail subprocess paths
    with patch("subprocess.run", return_value=types.SimpleNamespace(returncode=0, stdout=json.dumps({"streams": [{"width": 1280, "height": 720, "bit_rate": "500000"}]}))):
        assert standard_upload.extract_video_metadata("https://zoom.invalid/v") == ("1280x720", "500 kbps")
    with patch("subprocess.run", side_effect=FileNotFoundError):
        assert standard_upload.extract_video_metadata("https://zoom.invalid/v") == (None, None)
        assert standard_upload.generate_thumbnail("https://zoom.invalid/v") is None
    with patch("subprocess.run", return_value=types.SimpleNamespace(returncode=0, stdout=b"jpegbytes")):
        assert standard_upload.generate_thumbnail("https://zoom.invalid/v") == b"jpegbytes"

    bot = MagicMock()
    bot.send_message.return_value = 1

    # Invalid filter dates
    with patch.object(standard_upload, "ZoomClient") as zoom_cls:
        zoom_cls.return_value.iter_recordings.return_value = [_rec()]
        assert standard_upload.run_pipeline(bot, 7, filter_from="bad-date") == (0, 0, 0)
        assert standard_upload.run_pipeline(bot, 7, filter_to="bad-date") == (0, 0, 0)

    # Dry-run approval, skip, and quit
    r1, r2, r3 = _rec("r1", "G10 Algebra"), _rec("r2", "G10 Skip"), _rec("r3", "G10 Quit")
    bot.get_user_decision.side_effect = [
        ApprovalDecision("upload", "1"),
        ApprovalDecision("skip"),
        ApprovalDecision("quit"),
    ]
    bot.get_session_number.return_value = 1
    with patch.object(standard_upload, "ZoomClient") as zoom_cls:
        zoom_cls.return_value.iter_recordings.return_value = [r1, r2, r3]
        uploaded, skipped, failed = standard_upload.run_pipeline(bot, 7, dry_run=True)
    assert (uploaded, skipped, failed) == (1, 1, 0)

    # Live run with Drive auth failure and exception handling
    bot.reset_mock()
    bot.get_user_decision.side_effect = [ApprovalDecision("upload", "1"), ApprovalDecision("upload", "1")]
    with patch.object(standard_upload, "ZoomClient") as zoom_cls, \
         patch.object(standard_upload, "get_drive_service", side_effect=[RuntimeError("auth failed"), MagicMock()]), \
         patch.object(standard_upload, "next_session_for_grade", side_effect=RuntimeError("boom")):
        zoom_cls.return_value.iter_recordings.return_value = [_rec("rx1"), _rec("rx2")]
        uploaded, skipped, failed = standard_upload.run_pipeline(bot, 7, dry_run=False)
    assert (uploaded, skipped, failed) == (0, 0, 2)
    assert StateStore(state_file).get("rx2")["status"] == "failed"


# --------------------------------------------------------------------------- #
# telegram_bot.py & bot_runtime.py
# --------------------------------------------------------------------------- #

def test_telegram_bot_api_wrappers_and_webhook_methods(monkeypatch):
    with patch.object(telegram_bot.requests, "get", return_value=types.SimpleNamespace(status_code=200, json=lambda: {"result": []})):
        bot = TelegramBot("tok", "-100123", authorized_user_ids="42")

    with patch.object(telegram_bot.requests, "post", return_value=types.SimpleNamespace(status_code=200, json=lambda: {"ok": True, "result": {"message_id": 77}})):
        assert bot.set_webhook("https://example.com/hook", secret_token="sec") is True
        assert bot.delete_webhook() is True
        assert bot.send_message("hi", reply_markup={"inline_keyboard": []}) == 77
        assert bot.send_document(b"data", "a.zip") == 77
        assert bot.send_photo(b"img", caption="cap") == 77
        bot.edit_message(77, "edited")
        bot.answer_callback("cb1", "ok")

    with patch.object(telegram_bot.requests, "post", return_value=types.SimpleNamespace(status_code=500, text="err")):
        assert bot.set_webhook("https://example.com/hook") is False
        assert bot.delete_webhook() is False

    with patch.object(
        telegram_bot.requests,
        "get",
        side_effect=[
            types.SimpleNamespace(status_code=200, json=lambda: {"result": {"file_path": "docs/f.zip"}}),
            types.SimpleNamespace(status_code=200, content=b"zip-bytes"),
        ],
    ):
        assert bot.get_document_file("file-1") == b"zip-bytes"

    with patch.object(telegram_bot.requests, "get", return_value=types.SimpleNamespace(status_code=404, text="nope")):
        assert bot.get_document_file("file-missing") is None

    # Webhook 403 / 400 checks
    monkeypatch.setattr(config, "TELEGRAM_WEBHOOK_SECRET", "sec")
    app = bot_runtime._create_webhook_app(bot)
    client = app.test_client()
    assert client.post("/webhook/wrong-token", json={}).status_code == 403
    assert client.post(f"/webhook/{bot.token}", headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}, json={}).status_code == 403
    assert client.post(f"/webhook/{bot.token}", headers={"X-Telegram-Bot-Api-Secret-Token": "sec"}, data="bad", content_type="application/json").status_code == 400
    assert client.get("/health").status_code == 200


def test_bot_runtime_dispatch_commands_and_undo_admin_views(tmp_path: Path, monkeypatch):
    state_file = tmp_path / "processed.json"
    undo_file = tmp_path / "undo_history.json"
    state_file.write_text(json.dumps({
        "rec1": {"status": "uploaded", "folder": "IGCSE", "topic": "G10 Math", "at": "2026-12-05T10:00:00+00:00"},
        "rec2": {"status": "skipped", "folder": "Pre-igcse", "topic": "G9 Intro", "at": "2026-12-04T10:00:00+00:00"},
    }), encoding="utf-8")
    undo_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", state_file)
    monkeypatch.setattr(config, "UNDO_FILE", undo_file)

    bot = MagicMock()
    undo_admin._handle_status(bot)
    assert "Uploaded: <b>1</b>" in bot.send_message.call_args[0][0]
    undo_admin._handle_stats(bot)
    assert "Detailed Statistics" in bot.send_message.call_args[0][0]
    bot_runtime._dispatch_bot_command(bot, "help", 0)
    bot_runtime._dispatch_bot_command(bot, "undo_no", "")
    bot_runtime._dispatch_bot_command(bot, "reset_no", "")
    assert any("Commands" in call.args[0] for call in bot.send_message.call_args_list)

    # Corrupt state file reporting
    state_file.write_text("{corrupt", encoding="utf-8")
    undo_admin._handle_status(bot)
    assert "Could not read processed.json" in bot.send_message.call_args[0][0]


# --------------------------------------------------------------------------- #
# drive_api.py helper paths
# --------------------------------------------------------------------------- #

def test_drive_api_helpers_and_server_credentials_fail_closed(tmp_path: Path, monkeypatch):
    assert drive_api._is_retryable_http_error(_http_error(429)) is True
    assert drive_api._is_retryable_http_error(_http_error(503)) is True
    assert drive_api._is_retryable_http_error(_http_error(403, b"userRateLimitExceeded")) is True
    assert drive_api._is_retryable_http_error(_http_error(404)) is False

    # Server mode without token fails closed cleanly
    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "oauth")
    monkeypatch.setenv("SERVER_MODE", "1")
    with pytest.raises(RuntimeError, match="Google Drive token not found or invalid"):
        drive_api._load_google_credentials({"token_file": tmp_path / "missing_tok.json", "token_env": "GOOGLE_TOKEN_G10_JSON"})

    # Service account credentials loading
    sa_path = tmp_path / "sa.json"
    sa_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "GOOGLE_AUTH_MODE", "service_account")
    monkeypatch.setattr(config, "GOOGLE_SERVICE_ACCOUNT_FILE", sa_path)
    with patch.object(drive_api.service_account.Credentials, "from_service_account_file", return_value="sa-creds") as sa_mock:
        assert drive_api._load_google_credentials() == "sa-creds"
        sa_mock.assert_called_once()

    # find_file rejects ambiguous duplicates, drive_file_exists & create_folder_if_missing work
    class _Req:
        def __init__(self, res):
            self._res = res
        def execute(self, **_kw):
            return self._res

    dup_drive = MagicMock()
    dup_drive.files.return_value.list.return_value = _Req({"files": [{"id": "1"}, {"id": "2"}]})
    with pytest.raises(RuntimeError, match="Multiple Drive files"):
        drive_api.find_file(dup_drive, "fld", "vid.mp4")

    folder_drive = MagicMock()
    folder_drive.files.return_value.list.return_value = _Req({"files": []})
    folder_drive.files.return_value.create.return_value = _Req({"id": "new-fld"})
    assert drive_api.create_folder_if_missing(folder_drive, "parent", "Sub") == "new-fld"

    # get_next_session_number fails closed on None drive and paginates properly
    with pytest.raises(RuntimeError, match="Google Drive is required"):
        drive_api.get_next_session_number(None, "fld")

    paged_drive = MagicMock()
    paged_drive.files.return_value.list.side_effect = [
        _Req({"files": [{"name": "GMT20260101_G10_S2.mp4"}], "nextPageToken": "p2"}),
        _Req({"files": [{"name": "GMT20260102_G10_S5.mp4"}]}),
    ]
    assert drive_api.get_next_session_number(paged_drive, "fld") == 6

    # Invalid multi_upload folder key fails cleanly without corrupting selected_folders
    import multi_upload
    m_bot = MagicMock()
    m_bot._multi_state = {"phase": "folder", "selected_folders": set(), "msg_id": 1}
    multi_upload._handle_multi_toggle(m_bot, "NOT_A_REAL_FOLDER")
    assert m_bot._multi_state["selected_folders"] == set()
    assert "Invalid folder selection" in m_bot.send_message.call_args[0][0]

    # Single-process OS lock prevents concurrent bot_mode() execution on the same DATA_DIR
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "processed.json")
    monkeypatch.setattr(config, "UNDO_FILE", tmp_path / "undo_history.json")
    monkeypatch.setattr(config, "REQUIRE_PERSISTENT_STORAGE", False)
    with patch.object(config, "verify_persistent_storage", return_value=(True, "OK")), \
         patch("bot_runtime.TelegramBot", return_value=MagicMock()), \
         patch("bot_runtime.signal.signal"):
        from utils import single_instance_lock
        with single_instance_lock(tmp_path):
            assert bot_runtime.bot_mode(dry_run=True) == 1
