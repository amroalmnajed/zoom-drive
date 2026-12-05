"""Offline tests for Telegram command parsing. This module must never call Telegram."""
import sys
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from telegram_bot import TelegramBot


def _bot():
    bot = TelegramBot.__new__(TelegramBot)
    bot.chat_id = "42"
    bot.answer_callback = MagicMock()
    return bot


def test_reset_confirmation_callbacks_are_local():
    bot = _bot()
    yes = {"callback_query": {"id": "c1", "from": {"id": "42"}, "data": "resetyes:confirm"}}
    no = {"callback_query": {"id": "c2", "from": {"id": "42"}, "data": "resetno:confirm"}}
    assert bot._interpret(yes) == ("reset_yes", "confirm")
    assert bot._interpret(no) == ("reset_no", "confirm")


def test_undo_callbacks_are_local():
    bot = _bot()
    ask = {"callback_query": {"id": "c3", "from": {"id": "42"}, "data": "undo:abc"}}
    yes = {"callback_query": {"id": "c4", "from": {"id": "42"}, "data": "undoyes:abc"}}
    assert bot._interpret(ask) == ("undo_ask", "abc")
    assert bot._interpret(yes) == ("undo_yes", "abc")