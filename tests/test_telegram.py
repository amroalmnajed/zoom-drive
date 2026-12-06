"""Offline regression tests for Telegram authorization and command/callback parsing.

This module must never contact Telegram or perform real network/Drive calls.
"""
from __future__ import annotations

import json
import sys
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot_runtime
import config
import health_check
import telegram_bot
import undo_admin
from models import ApprovalRequest, Recording
from telegram_bot import TelegramBot


@pytest.fixture(autouse=True)
def _block_real_telegram_http(monkeypatch):
    """Ensure no test ever sends real HTTP requests to Telegram."""
    def _forbidden(*args, **kwargs):
        raise AssertionError(f"Unexpected real HTTP call in Telegram test: {args!r}")

    monkeypatch.setattr(telegram_bot.requests, "get", _forbidden)
    monkeypatch.setattr(telegram_bot.requests, "post", _forbidden)


def _bot(chat_id: object = "42", authorized_user_ids: object = "42") -> TelegramBot:
    bot = TelegramBot.__new__(TelegramBot)
    bot.token = "dummy-bot-token"
    bot.chat_id = "" if chat_id is None else str(chat_id)
    bot.authorized_user_ids = authorized_user_ids
    bot.base_url = "https://api.telegram.org/botdummy-bot-token"
    bot.offset = 0
    bot._queue = []
    bot._multi_state = None
    bot.answer_callback = MagicMock()
    bot.send_message = MagicMock(return_value=101)
    bot.edit_message = MagicMock()
    bot.get_document_file = MagicMock()
    return bot


def _msg_update(
    *,
    user_id: object,
    chat_id: object,
    text: str = "/run",
    key: str = "message",
    extra: dict | None = None,
) -> dict:
    msg: dict = {"chat": {"id": chat_id}}
    if user_id is not None:
        msg["from"] = {"id": user_id}
    if text is not None:
        msg["text"] = text
    if extra:
        msg.update(extra)
    return {"update_id": 1, key: msg}


def _cb_update(
    *,
    user_id: object,
    chat_id: object | None,
    data: str,
    cb_id: str = "cb1",
    include_message: bool = True,
) -> dict:
    cb: dict = {"id": cb_id, "data": data}
    if user_id is not None:
        cb["from"] = {"id": user_id}
    if include_message:
        msg: dict = {}
        if chat_id is not None:
            msg["chat"] = {"id": chat_id}
        cb["message"] = msg
    return {"update_id": 2, "callback_query": cb}


def _dummy_recording() -> Recording:
    return Recording(
        meeting_id="m1",
        meeting_uuid="u1",
        topic="G10 Algebra",
        host_email="host@example.com",
        start_time=datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
        duration_min=45,
        file_id="f1",
        file_size=1024 * 1024,
        download_url="https://zoom.example/dl",
        recording_type="shared_screen_with_speaker_view",
    )


def test_reset_confirmation_callbacks_are_local():
    bot = _bot(chat_id="42", authorized_user_ids="42")
    yes = _cb_update(user_id="42", chat_id="42", data="resetyes:confirm", cb_id="c1")
    no = _cb_update(user_id="42", chat_id="42", data="resetno:confirm", cb_id="c2")
    assert bot._interpret(yes) == ("reset_yes", "confirm")
    assert bot._interpret(no) == ("reset_no", "confirm")


def test_undo_callbacks_are_local():
    bot = _bot(chat_id="42", authorized_user_ids="42")
    ask = _cb_update(user_id="42", chat_id="42", data="undo:abc", cb_id="c3")
    yes = _cb_update(user_id="42", chat_id="42", data="undoyes:abc", cb_id="c4")
    assert bot._interpret(ask) == ("undo_ask", "abc")
    assert bot._interpret(yes) == ("undo_yes", "abc")


def test_authorized_user_sends_run_in_allowed_private_chat():
    bot = _bot(chat_id="5674439345", authorized_user_ids="5674439345")
    update = _msg_update(user_id=5674439345, chat_id=5674439345, text="/run")
    assert bot.process_update(update) == ("run", config.LOOKBACK_DAYS)
    bot.send_message.assert_called_once()


def test_authorized_users_work_in_allowed_group_chat():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101, 202")
    for uid in (101, 202):
        assert bot.process_update(
            _msg_update(user_id=uid, chat_id=-1001234567890, text="/run 14")
        ) == ("run", 14)


def test_unauthorized_user_sends_run_in_allowed_group_is_rejected():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101,202")
    for cmd in ("/run", "/run --dry", "/multi", "/undo", "/reset", "/backup", "/status", "/stats", "/help", "/unknown"):
        assert bot.process_update(
            _msg_update(user_id=999, chat_id=-1001234567890, text=cmd)
        ) is None
    assert bot.process_update(
        _msg_update(user_id=999, chat_id=-1001234567890, text="/run", key="edited_message")
    ) is None
    assert bot.process_update(
        _msg_update(user_id=999, chat_id=-1001234567890, text="hello")
    ) is None
    bot.send_message.assert_not_called()


def test_authorized_user_sends_run_in_disallowed_chat_is_rejected():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    # Disallowed group
    assert bot.process_update(_msg_update(user_id=101, chat_id=-1009999999999, text="/run")) is None
    # Private chat when only group chat is configured
    assert bot.process_update(_msg_update(user_id=101, chat_id=101, text="/run")) is None
    bot.send_message.assert_not_called()


def test_unauthorized_group_member_uploads_zip_is_rejected_without_restore():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    upload_update = _msg_update(
        user_id=999,
        chat_id=-1001234567890,
        text=None,
        extra={"document": {"file_id": "tg-doc-1", "file_name": "backup.zip"}},
    )
    with patch.object(undo_admin, "_handle_restore_from_telegram") as restore_handler:
        result = bot.process_update(upload_update)
    assert result is None
    restore_handler.assert_not_called()
    bot.get_document_file.assert_not_called()
    bot.send_message.assert_not_called()


def test_authorized_user_uploads_valid_zip_proceeds_to_restore_handler():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    upload_update = _msg_update(
        user_id=101,
        chat_id=-1001234567890,
        text=None,
        extra={"document": {"file_id": "tg-doc-2", "file_name": "backup.zip"}},
    )
    result = bot.process_update(upload_update)
    assert result == ("restore", ("tg-doc-2", "backup.zip"))
    with patch.object(bot_runtime, "_handle_restore_from_telegram") as restore_handler:
        cmd, arg = result
        bot_runtime._dispatch_bot_command(bot, cmd, arg)
    restore_handler.assert_called_once_with(bot, "tg-doc-2", "backup.zip")


def test_unauthorized_user_presses_undo_confirmation_causes_no_drive_action():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    for data in ("undo:entry1", "undoyes:entry1", "undono:entry1"):
        cb = _cb_update(user_id=999, chat_id=-1001234567890, data=data)
        with patch.object(undo_admin, "get_drive_service") as drive_mock:
            assert bot.process_update(cb) is None
            drive_mock.assert_not_called()
    bot.answer_callback.assert_not_called()
    bot.send_message.assert_not_called()


def test_unauthorized_user_presses_reset_confirmation_causes_no_reset():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "processed.json"
        state_file.write_text('{"rec1": {"status": "uploaded"}}', encoding="utf-8")
        cb = _cb_update(user_id=999, chat_id=-1001234567890, data="resetyes:confirm")
        with patch.object(config, "STATE_FILE", state_file):
            assert bot.process_update(cb) is None
        assert json.loads(state_file.read_text(encoding="utf-8")) == {"rec1": {"status": "uploaded"}}
    bot.answer_callback.assert_not_called()
    bot.send_message.assert_not_called()


def test_callback_without_verifiable_originating_chat_is_rejected():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    no_message = _cb_update(user_id=101, chat_id=None, data="undoyes:entry1", include_message=False)
    inline_message = {
        "update_id": 3,
        "callback_query": {
            "id": "cb-inline",
            "from": {"id": 101},
            "inline_message_id": "inline-123",
            "data": "undoyes:entry1",
        },
    }
    no_chat = _cb_update(user_id=101, chat_id=None, data="resetyes:confirm", include_message=True)
    wrong_chat = _cb_update(user_id=101, chat_id=-1009999999999, data="undoyes:entry1")
    for cb in (no_message, inline_message, no_chat, wrong_chat):
        assert bot.process_update(cb) is None
    bot.answer_callback.assert_not_called()
    bot.send_message.assert_not_called()


def test_callback_sender_matching_group_chat_id_is_rejected():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    spoofed = _cb_update(user_id="-1001234567890", chat_id="-1001234567890", data="undoyes:entry1")
    assert bot.process_update(spoofed) is None
    bot.answer_callback.assert_not_called()


def test_sender_chat_and_bot_senders_are_rejected():
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    anon_admin = _msg_update(
        user_id=101,
        chat_id=-1001234567890,
        text="/run",
        extra={"sender_chat": {"id": -1001234567890, "type": "supergroup"}},
    )
    bot_msg = {
        "update_id": 4,
        "message": {
            "from": {"id": 101, "is_bot": True},
            "chat": {"id": -1001234567890},
            "text": "/run",
        },
    }
    bot_cb = {
        "update_id": 5,
        "callback_query": {
            "id": "cb-bot",
            "from": {"id": 101, "is_bot": True},
            "message": {"chat": {"id": -1001234567890}},
            "data": "undoyes:entry1",
        },
    }
    assert bot.process_update(anon_admin) is None
    assert bot.process_update(bot_msg) is None
    assert bot.process_update(bot_cb) is None


@pytest.mark.parametrize(
    "bad_auth",
    [
        None,
        "",
        "   ",
        "not-a-number",
        "101,not-a-number",
        "-1001234567890",
        "101,-1001234567890",
        "0",
        "101,",
        ",",
        "0101",
        True,
        [],
        set(),
        ["101", "bad"],
    ],
)
def test_missing_or_malformed_authorization_config_denies_privileged_operations(bad_auth):
    # Even if chat_id looks like private user ID 101, missing/malformed auth must fail closed.
    bot = _bot(chat_id="101", authorized_user_ids=bad_auth)
    assert not bot.has_valid_authorization()
    assert bot.process_update(_msg_update(user_id=101, chat_id=101, text="/run")) is None
    assert bot.process_update(
        _msg_update(
            user_id=101,
            chat_id=101,
            text=None,
            extra={"document": {"file_id": "doc1", "file_name": "backup.zip"}},
        )
    ) is None
    assert bot.process_update(_cb_update(user_id=101, chat_id=101, data="undoyes:entry1")) is None
    assert bot.process_update(_cb_update(user_id=101, chat_id=101, data="resetyes:confirm")) is None
    bot.send_message.assert_not_called()
    bot.answer_callback.assert_not_called()


def test_bot_without_authorized_user_ids_attribute_fails_closed():
    bot = TelegramBot.__new__(TelegramBot)
    bot.chat_id = "42"
    bot.answer_callback = MagicMock()
    bot.send_message = MagicMock()
    assert not bot.has_valid_authorization()
    assert bot._interpret(_msg_update(user_id=42, chat_id=42, text="/run")) is None
    assert bot._interpret(_cb_update(user_id=42, chat_id=42, data="undoyes:abc")) is None
    bot.answer_callback.assert_not_called()
    bot.send_message.assert_not_called()


def test_missing_or_malformed_chat_id_fails_closed():
    for bad_chat in ("", "   ", None, "0", "abc", "42,43", "042"):
        bot = _bot(chat_id=bad_chat, authorized_user_ids="101")
        assert not bot.has_valid_authorization()
        assert bot.process_update(_msg_update(user_id=101, chat_id=42, text="/run")) is None
        assert bot.process_update(_cb_update(user_id=101, chat_id=42, data="undoyes:abc")) is None


def test_init_reads_config_and_avoids_network_when_requests_mocked(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "101,202")
    with patch.object(
        telegram_bot.requests,
        "get",
        return_value=types.SimpleNamespace(status_code=200, json=lambda: {"result": [{"update_id": 9}]}),
    ) as get_mock:
        bot = TelegramBot("tok", "-1001234567890")
    get_mock.assert_called_once()
    assert bot.offset == 10
    assert bot.has_valid_authorization()
    assert bot.process_update(_msg_update(user_id=202, chat_id=-1001234567890, text="/status")) == ("status", 0)
    assert bot.process_update(_msg_update(user_id=303, chat_id=-1001234567890, text="/status")) is None


def test_get_user_decision_enforces_user_and_originating_chat(monkeypatch):
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    req = ApprovalRequest(_dummy_recording(), index=1, total=1, suggested_key="1", matched_keyword="G10")

    poll_responses = [
        # Poll 1: unauthorized group member, callback missing chat, wrong chat
        types.SimpleNamespace(
            status_code=200,
            json=lambda: {
                "result": [
                    {
                        "update_id": 10,
                        "callback_query": {
                            "id": "cb-unauth",
                            "from": {"id": 999},
                            "message": {"chat": {"id": -1001234567890}},
                            "data": "quit",
                        },
                    },
                    {
                        "update_id": 11,
                        "callback_query": {
                            "id": "cb-nochat",
                            "from": {"id": 101},
                            "data": "quit",
                        },
                    },
                    {
                        "update_id": 12,
                        "callback_query": {
                            "id": "cb-wrongchat",
                            "from": {"id": 101},
                            "message": {"chat": {"id": 101}},
                            "data": "quit",
                        },
                    },
                ]
            },
        ),
        # Poll 2: authorized user in allowed group approves
        types.SimpleNamespace(
            status_code=200,
            json=lambda: {
                "result": [
                    {
                        "update_id": 13,
                        "callback_query": {
                            "id": "cb-auth",
                            "from": {"id": 101},
                            "message": {"chat": {"id": -1001234567890}},
                            "data": "ok:1",
                        },
                    }
                ]
            },
        ),
    ]

    monkeypatch.setattr(telegram_bot.requests, "get", MagicMock(side_effect=poll_responses))
    decision = bot.get_user_decision(req)
    assert decision.action == "upload"
    assert decision.folder_key == "1"
    bot.answer_callback.assert_called_once_with("cb-auth", "Processing selection...")


def test_get_session_number_enforces_user_and_chat_for_messages_and_callbacks(monkeypatch):
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    rec = _dummy_recording()
    folder = {"name": "IGCSE", "code": "G10"}

    poll_responses = [
        # Poll 1: unauthorized user text, authorized user in wrong chat, callback missing chat
        types.SimpleNamespace(
            status_code=200,
            json=lambda: {
                "result": [
                    {
                        "update_id": 20,
                        "message": {"from": {"id": 999}, "chat": {"id": -1001234567890}, "text": "99"},
                    },
                    {
                        "update_id": 21,
                        "message": {"from": {"id": 101}, "chat": {"id": 101}, "text": "88"},
                    },
                    {
                        "update_id": 22,
                        "callback_query": {"id": "cb-nochat", "from": {"id": 101}, "data": "s:77"},
                    },
                ]
            },
        ),
        # Poll 2: authorized user sends custom session in allowed group
        types.SimpleNamespace(
            status_code=200,
            json=lambda: {
                "result": [
                    {
                        "update_id": 23,
                        "message": {"from": {"id": 101}, "chat": {"id": -1001234567890}, "text": "26"},
                    }
                ]
            },
        ),
    ]

    monkeypatch.setattr(telegram_bot.requests, "get", MagicMock(side_effect=poll_responses))
    session_num = bot.get_session_number(rec, folder, auto_s=5)
    assert session_num == 26
    bot.answer_callback.assert_not_called()


def test_webhook_rejects_unauthorized_updates_and_accepts_authorized_update(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_WEBHOOK_SECRET", "hook-secret")
    bot = _bot(chat_id="-1001234567890", authorized_user_ids="101")
    app = bot_runtime._create_webhook_app(bot)
    client = app.test_client()

    # Unauthorized group member update
    resp = client.post(
        f"/webhook/{bot.token}",
        headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"},
        json=_msg_update(user_id=999, chat_id=-1001234567890, text="/reset"),
    )
    assert resp.status_code == 200
    assert bot._queue == []
    bot.send_message.assert_not_called()

    # Callback without originating chat
    resp = client.post(
        f"/webhook/{bot.token}",
        headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"},
        json=_cb_update(user_id=101, chat_id=None, data="undoyes:abc", include_message=False),
    )
    assert resp.status_code == 200
    assert bot._queue == []

    # Authorized user in allowed group
    resp = client.post(
        f"/webhook/{bot.token}",
        headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"},
        json=_msg_update(user_id=101, chat_id=-1001234567890, text="/run 7"),
    )
    assert resp.status_code == 200
    assert bot._queue == [("run", 7)]


def test_validate_config_and_health_check_require_valid_authorized_users(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ZOOM_ACCOUNT_ID", "za")
    monkeypatch.setattr(config, "ZOOM_CLIENT_ID", "zc")
    monkeypatch.setattr(config, "ZOOM_CLIENT_SECRET", "zs")
    monkeypatch.setattr(config, "ZOOM_USER_ID", "zu")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "bot-tok")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "-1001234567890")
    monkeypatch.setattr(
        config,
        "PART_ROUTING",
        {
            "G9": {"1": {"folder_id": "g9f1", "index_file_id": "g9i1"}},
            "G10": {"1": {"folder_id": "g10f1", "index_file_id": "g10i1"}},
        },
    )
    monkeypatch.setenv("PORT", "8080")

    # Missing authorized users -> fail closed
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "")
    with pytest.raises(ValueError, match="TELEGRAM_AUTHORIZED_USER_IDS"):
        config.validate_config(need_google=False)
    ok, _ = health_check.check_telegram_credentials()
    assert ok is False

    # Group ID placed into authorized user IDs -> fail closed
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "-1001234567890")
    with pytest.raises(ValueError, match="TELEGRAM_AUTHORIZED_USER_IDS"):
        config.validate_config(need_google=False)
    ok, _ = health_check.check_telegram_credentials()
    assert ok is False

    # Invalid chat ID -> fail closed
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "101,202")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "not-numeric")
    with pytest.raises(ValueError, match="TELEGRAM_CHAT_ID"):
        config.validate_config(need_google=False)
    ok, _ = health_check.check_telegram_credentials()
    assert ok is False

    # Valid config passes
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "-1001234567890")
    monkeypatch.setattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "101, 202")
    config.validate_config(need_google=False)
    ok, msg = health_check.check_telegram_credentials()
    assert ok is True
    assert msg == "OK"
