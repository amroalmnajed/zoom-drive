import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

import requests

import config
from models import Recording, ApprovalRequest, ApprovalDecision
from utils import human_duration, human_size

log = logging.getLogger("zoom_to_drive")

_UNSET = object()


class TelegramBot:
    """Telegram Bot API wrapper with unified user and chat authorization."""

    def __init__(
        self,
        token: str,
        chat_id: str,
        authorized_user_ids: object = _UNSET,
    ) -> None:
        self.token = token
        self.chat_id = "" if chat_id is None else str(chat_id)
        if authorized_user_ids is _UNSET:
            authorized_user_ids = getattr(config, "TELEGRAM_AUTHORIZED_USER_IDS", "")
        self.authorized_user_ids = authorized_user_ids
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.offset = 0
        self._queue: list[tuple] = []     # interpreted commands waiting to be returned
        self._multi_state = None          # Track multi-folder selection state
        if not self.has_valid_authorization():
            log.warning(
                "Telegram authorization is missing or invalid; incoming updates will be rejected (fail closed)."
            )
        self._flush_old_updates()

    def _authorization_context(self) -> Optional[tuple[int, frozenset[int]]]:
        """Return (allowed_chat_id, authorized_user_ids) or None if config is missing or malformed."""
        allowed_chat_id = config.parse_telegram_chat_id(getattr(self, "chat_id", None))
        auth_raw = getattr(self, "authorized_user_ids", None)
        valid, authorized_users, _ = config.validate_telegram_authorized_user_ids(auth_raw)
        if allowed_chat_id is None or not valid or not authorized_users:
            return None
        return allowed_chat_id, authorized_users

    def has_valid_authorization(self) -> bool:
        """Return True when both allowed chat ID and authorized user IDs are validly configured."""
        return self._authorization_context() is not None

    @staticmethod
    def _is_authorized_user(user_obj: object, authorized_users: frozenset[int]) -> bool:
        if not isinstance(user_obj, dict):
            return False
        if bool(user_obj.get("is_bot")):
            return False
        user_id = config.parse_telegram_user_id(user_obj.get("id"))
        return user_id is not None and user_id in authorized_users

    @classmethod
    def _is_authorized_callback(
        cls,
        cb: object,
        allowed_chat_id: int,
        authorized_users: frozenset[int],
    ) -> bool:
        if not isinstance(cb, dict):
            return False
        if not cls._is_authorized_user(cb.get("from"), authorized_users):
            return False
        cb_msg = cb.get("message")
        if not isinstance(cb_msg, dict):
            return False
        chat_obj = cb_msg.get("chat")
        if not isinstance(chat_obj, dict):
            return False
        origin_chat_id = config.parse_telegram_chat_id(chat_obj.get("id"))
        return origin_chat_id is not None and origin_chat_id == allowed_chat_id

    @classmethod
    def _is_authorized_message(
        cls,
        msg: object,
        allowed_chat_id: int,
        authorized_users: frozenset[int],
    ) -> bool:
        if not isinstance(msg, dict):
            return False
        if msg.get("sender_chat") is not None:
            return False
        if not cls._is_authorized_user(msg.get("from"), authorized_users):
            return False
        chat_obj = msg.get("chat")
        if not isinstance(chat_obj, dict):
            return False
        msg_chat_id = config.parse_telegram_chat_id(chat_obj.get("id"))
        return msg_chat_id is not None and msg_chat_id == allowed_chat_id

    def is_authorized_update(self, update: object) -> bool:
        """Enforce one fail-closed authorization policy for every incoming Telegram update."""
        if not isinstance(update, dict):
            return False
        ctx = self._authorization_context()
        if ctx is None:
            return False
        allowed_chat_id, authorized_users = ctx

        if "callback_query" in update and update["callback_query"] is not None:
            return self._is_authorized_callback(update["callback_query"], allowed_chat_id, authorized_users)
        if "message" in update and update["message"] is not None:
            return self._is_authorized_message(update["message"], allowed_chat_id, authorized_users)
        if "edited_message" in update and update["edited_message"] is not None:
            return self._is_authorized_message(update["edited_message"], allowed_chat_id, authorized_users)
        return False

    def _log_unauthorized_update(self, update: object) -> None:
        """Log rejected update context without mutating state or sending Telegram messages."""
        if not isinstance(update, dict):
            log.warning("Rejected non-dict Telegram update.")
            return
        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cb = update["callback_query"]
            sender = cb.get("from") if isinstance(cb.get("from"), dict) else {}
            msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            log.warning(
                "Rejected unauthorized Telegram callback_query (from_id=%r, chat_id=%r).",
                sender.get("id"),
                chat.get("id"),
            )
            return
        msg = update.get("message") if isinstance(update.get("message"), dict) else update.get("edited_message")
        if isinstance(msg, dict):
            sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            log.warning(
                "Rejected unauthorized Telegram message (from_id=%r, chat_id=%r, has_sender_chat=%s).",
                sender.get("id"),
                chat.get("id"),
                msg.get("sender_chat") is not None,
            )
            return
        log.warning("Rejected unsupported or unauthorized Telegram update (keys=%s).", list(update.keys()))

    def _flush_old_updates(self) -> None:
        try:
            resp = requests.get(f"{self.base_url}/getUpdates", params={"offset": -1, "timeout": 1}, timeout=5)
            if resp.status_code == 200:
                results = resp.json().get("result", [])
                if results:
                    self.offset = results[-1]["update_id"] + 1
        except Exception:
            pass

    def set_webhook(self, webhook_url: str, secret_token: Optional[str] = None) -> bool:
        """Register webhook URL with Telegram.

        Args:
            webhook_url: Full webhook URL
            secret_token: Optional secret token for security

        Returns:
            True if successful, False otherwise
        """
        try:
            payload = {"url": webhook_url}
            if secret_token:
                payload["secret_token"] = secret_token
            resp = requests.post(f"{self.base_url}/setWebhook", json=payload, timeout=15)
            if resp.status_code == 200:
                result = resp.json()
                if result.get("ok"):
                    log.info("Webhook set successfully: %s", webhook_url)
                    return True
                else:
                    log.error("Failed to set webhook: %s", result.get("description"))
                    return False
            else:
                log.error("Webhook set request failed: %s", resp.text)
                return False
        except Exception as exc:
            log.error("Error setting webhook: %s", exc)
            return False

    def delete_webhook(self) -> bool:
        """Delete webhook and return to polling mode.

        Returns:
            True if successful, False otherwise
        """
        try:
            resp = requests.post(f"{self.base_url}/deleteWebhook", timeout=15)
            if resp.status_code == 200:
                result = resp.json()
                if result.get("ok"):
                    log.info("Webhook deleted successfully")
                    return True
                else:
                    log.error("Failed to delete webhook: %s", result.get("description"))
                    return False
            else:
                log.error("Webhook delete request failed: %s", resp.text)
                return False
        except Exception as exc:
            log.error("Error deleting webhook: %s", exc)
            return False

    def process_update(self, update: dict) -> Optional[tuple[str, object]]:
        """Process a Telegram update (from webhook or polling).

        Args:
            update: Telegram update object

        Returns:
            (command, arg) tuple or None
        """
        return self._interpret(update)

    def send_message(self, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        try:
            resp = requests.post(f"{self.base_url}/sendMessage", json=payload, timeout=15)
            if resp.status_code == 200:
                return resp.json()["result"]["message_id"]
        except Exception as exc:
            log.error("Telegram send error: %s", exc)
        return None

    def edit_message(self, message_id: int, text: str) -> None:
        payload = {"chat_id": self.chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
        try:
            requests.post(f"{self.base_url}/editMessageText", json=payload, timeout=10)
        except Exception:
            pass

    def send_document(self, file_data: bytes, filename: str) -> Optional[int]:
        """Send a document file via Telegram.

        Args:
            file_data: Binary data of the file to send
            filename: Name of the file to send

        Returns:
            Message ID if successful, None otherwise
        """
        import io
        try:
            files = {"document": (filename, io.BytesIO(file_data))}
            payload = {"chat_id": self.chat_id}
            resp = requests.post(f"{self.base_url}/sendDocument", data=payload, files=files, timeout=60)
            if resp.status_code == 200:
                return resp.json()["result"]["message_id"]
        except Exception as exc:
            log.error("Telegram send document error: %s", exc)
        return None

    def get_document_file(self, file_id: str) -> Optional[bytes]:
        """Download a document file from Telegram.

        Args:
            file_id: Telegram file ID

        Returns:
            File data as bytes, or None if failed
        """
        try:
            # Get file path
            resp = requests.get(f"{self.base_url}/getFile", params={"file_id": file_id}, timeout=15)
            if resp.status_code != 200:
                log.error("Failed to get file info: %s", resp.text)
                return None

            file_path = resp.json().get("result", {}).get("file_path")
            if not file_path:
                log.error("No file path in response")
                return None

            # Download the file
            download_url = f"https://api.telegram.org/file/bot{self.token}/{file_path}"
            resp = requests.get(download_url, timeout=60)
            if resp.status_code == 200:
                return resp.content
            else:
                log.error("Failed to download file: %s", resp.text)
                return None
        except Exception as exc:
            log.error("Telegram get document error: %s", exc)
            return None

    def send_photo(self, photo_data: bytes, caption: str = "") -> Optional[int]:
        """Send a photo via Telegram.

        Args:
            photo_data: Binary data of the photo to send
            caption: Optional caption for the photo

        Returns:
            Message ID if successful, None otherwise
        """
        import io
        try:
            files = {"photo": (f"thumbnail.jpg", io.BytesIO(photo_data))}
            payload = {"chat_id": self.chat_id}
            if caption:
                payload["caption"] = caption
            resp = requests.post(f"{self.base_url}/sendPhoto", data=payload, files=files, timeout=60)
            if resp.status_code == 200:
                return resp.json()["result"]["message_id"]
        except Exception as exc:
            log.error("Telegram send photo error: %s", exc)
        return None

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            requests.post(f"{self.base_url}/answerCallbackQuery", json={"callback_query_id": callback_id, "text": text}, timeout=5)
        except Exception:
            pass

    def get_user_decision(self, request: ApprovalRequest) -> ApprovalDecision:
        rec = request.recording
        folders = config.FOLDERS
        sug = folders[request.suggested_key]
        start = rec.local_start()
        start_str = f"{start:%Y-%m-%d %H:%M}" if start else "unknown"
        why = f'matched "{request.matched_keyword}"' if request.matched_keyword else "default folder"

        lines = [
            f"📹 <b>New Recording ({request.index}/{request.total})</b>",
            "",
            f"<b>Title:</b> {rec.topic}",
            f"<b>Host:</b> {rec.host_email}",
            f"<b>Started:</b> {start_str}",
            f"<b>Duration:</b> {human_duration(rec.duration_min)} | <b>Size:</b> {human_size(rec.file_size)}",
        ]

        # Add participants if available
        if rec.participants and len(rec.participants) > 0:
            participant_list = ", ".join(rec.participants[:5])
            if len(rec.participants) > 5:
                participant_list += f" (+{len(rec.participants) - 5} more)"
            lines.append(f"<b>Participants:</b> {participant_list}")

        # Add video metadata if available
        if rec.resolution or rec.bitrate:
            metadata_parts = []
            if rec.resolution:
                metadata_parts.append(f"Resolution: {rec.resolution}")
            if rec.bitrate:
                metadata_parts.append(f"Bitrate: {rec.bitrate}")
            lines.append(f"<b>Video:</b> {', '.join(metadata_parts)}")

        lines.append("")
        lines.append(f"<b>Suggested Folder:</b> [{request.suggested_key}] {sug['name']} ({why})")
        msg_text = "\n".join(lines)

        keyboard = [
            [{"text": f"✅ Accept [{sug['name']}]", "callback_data": f"ok:{request.suggested_key}"}]
        ]
        folder_buttons = []
        for k, f in folders.items():
            folder_buttons.append({"text": f"{k}) {f['code']}", "callback_data": f"f:{k}"})
        keyboard.append(folder_buttons)
        keyboard.append([
            {"text": "⏭ Skip", "callback_data": "skip"},
            {"text": "🛑 Quit", "callback_data": "quit"}
        ])

        msg_id = self.send_message(msg_text, reply_markup={"inline_keyboard": keyboard})
        print(f"\n[Telegram] Approval request sent for: {rec.topic}. Waiting for input on Telegram...")

        while True:
            try:
                resp = requests.get(f"{self.base_url}/getUpdates", params={"offset": self.offset, "timeout": 30}, timeout=35)
                if resp.status_code != 200:
                    time.sleep(2)
                    continue
                updates = resp.json().get("result", [])
                for u in updates:
                    if isinstance(u, dict) and "update_id" in u:
                        self.offset = u["update_id"] + 1
                    if not self.is_authorized_update(u):
                        self._log_unauthorized_update(u)
                        continue
                    if "callback_query" in u and u["callback_query"] is not None:
                        cb = u["callback_query"]
                        cb_id = cb.get("id")
                        data = str(cb.get("data", ""))

                        if data == "skip":
                            if cb_id:
                                self.answer_callback(cb_id, "Processing selection...")
                            if msg_id: self.edit_message(msg_id, f"⏭ <b>Skipped:</b> {rec.topic}")
                            return ApprovalDecision("skip")
                        if data == "quit":
                            if cb_id:
                                self.answer_callback(cb_id, "Processing selection...")
                            if msg_id: self.edit_message(msg_id, "🛑 <b>Stopped execution.</b>")
                            return ApprovalDecision("quit")
                        if data.startswith("ok:") or data.startswith("f:"):
                            f_key = data.split(":", 1)[1]
                            if f_key not in folders:
                                continue
                            if cb_id:
                                self.answer_callback(cb_id, "Processing selection...")
                            chosen = folders[f_key]['name']
                            if msg_id: self.edit_message(msg_id, f"✅ <b>Approved for:</b> {chosen} | {rec.topic}")
                            return ApprovalDecision("upload", f_key)
            except Exception as exc:
                log.warning("Telegram polling retry: %s", exc)
                time.sleep(2)

    def get_session_number(self, rec: Recording, folder: dict, auto_s: int) -> int:
        code = folder.get("code", "Course")
        if rec.start_time:
            d_str = rec.start_time.astimezone(timezone.utc).strftime("%Y%m%d")
        else:
            d_str = datetime.now(timezone.utc).strftime("%Y%m%d")

        lines = [
            f"📁 <b>Target Folder:</b> {folder['name']} ({code})",
            f"<b>Auto-detected Session:</b> S{auto_s}",
            f"<b>Filename Preview:</b> <code>GMT{d_str}_{code}_S{auto_s}.mp4</code>",
            "",
            f"Click <b>Use S{auto_s}</b> or reply with a custom number (e.g. 26)."
        ]
        text = "\n".join(lines)

        keyboard = [[{"text": f"✅ Use S{auto_s}", "callback_data": f"s:{auto_s}"}]]
        msg_id = self.send_message(text, reply_markup={"inline_keyboard": keyboard})
        print(f"[Telegram] Session prompt sent (Auto: S{auto_s}). Waiting for input on Telegram...")

        while True:
            try:
                resp = requests.get(f"{self.base_url}/getUpdates", params={"offset": self.offset, "timeout": 30}, timeout=35)
                if resp.status_code != 200:
                    time.sleep(2)
                    continue
                updates = resp.json().get("result", [])
                for u in updates:
                    if isinstance(u, dict) and "update_id" in u:
                        self.offset = u["update_id"] + 1
                    if not self.is_authorized_update(u):
                        self._log_unauthorized_update(u)
                        continue
                    if "callback_query" in u and u["callback_query"] is not None:
                        cb = u["callback_query"]
                        cb_id = cb.get("id")
                        data = str(cb.get("data", ""))
                        if data.startswith("s:"):
                            raw_s = data.split(":", 1)[1]
                            if not (raw_s.isascii() and raw_s.isdigit()):
                                continue
                            s_num = int(raw_s)
                            if s_num < 1 or s_num > 999:
                                continue
                            if cb_id:
                                self.answer_callback(cb_id, f"Session S{s_num} confirmed!")
                            if msg_id: self.edit_message(msg_id, f"🎯 <b>Confirmed Session:</b> S{s_num}")
                            return s_num
                    elif "message" in u and u["message"] is not None:
                        msg = u["message"]
                        txt = (msg.get("text") or "").strip().lower()
                        if txt.startswith("s"):
                            txt = txt[1:]
                        if txt.isascii() and txt.isdigit():
                            s_num = int(txt)
                            if s_num < 1 or s_num > 999:
                                self.send_message(f"❌ Invalid session number: {s_num}. Please enter a number between 1 and 999.")
                                continue
                            if msg_id: self.edit_message(msg_id, f"🎯 <b>Custom Session:</b> S{s_num}")
                            return s_num
            except Exception as exc:
                log.warning("Telegram polling retry: %s", exc)
                time.sleep(2)

    def _interpret(self, u: dict) -> Optional[tuple[str, object]]:
        """Turn one authorized Telegram update into (command, arg), or None to ignore it."""
        if not self.is_authorized_update(u):
            self._log_unauthorized_update(u)
            return None

        cb = u.get("callback_query")
        if cb:
            cb_id = cb.get("id")
            data = str(cb.get("data", ""))
            for prefix, cmd in (("undoyes:", "undo_yes"), ("undono:", "undo_no"), ("undo:", "undo_ask"), ("resetyes:", "reset_yes"), ("resetno:", "reset_no")):
                if data.startswith(prefix):
                    if cb_id:
                        self.answer_callback(cb_id)
                    return cmd, data[len(prefix):]
            # Handle multi-folder callbacks
            if data.startswith("multi_rec:"):
                if cb_id:
                    self.answer_callback(cb_id)
                return "multi_rec_select", data.split(":", 1)[1]
            if data.startswith("multi_folder:"):
                if cb_id:
                    self.answer_callback(cb_id)
                return "multi_toggle", data.split(":", 1)[1]
            if data == "multi_action:upload":
                if cb_id:
                    self.answer_callback(cb_id)
                return "multi_upload", ""
            if data == "multi_action:cancel":
                if cb_id:
                    self.answer_callback(cb_id)
                return "multi_cancel", ""
            return None

        msg = u.get("message") or u.get("edited_message")
        if not msg:
            return None

        # Check for document upload (restore command)
        if "document" in msg and msg["document"] is not None:
            document = msg["document"]
            if not isinstance(document, dict):
                return None
            file_id = document.get("file_id")
            if not file_id:
                return None
            file_name = document.get("file_name") or "unknown.zip"
            self.send_message(f"📄 <b>Document received:</b> {file_name}\n\nAttempting to restore...")
            return "restore", (file_id, file_name)

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return None
        parts = text.split()
        cmd = parts[0].lstrip("/").split("@")[0].lower()

        if cmd == "run":
            days = config.LOOKBACK_DAYS
            dry_run = False
            if len(parts) > 1:
                if parts[1].isascii() and parts[1].isdigit():
                    days = int(parts[1])
                elif parts[1] == "--dry":
                    dry_run = True
                    if len(parts) > 2 and parts[2].isascii() and parts[2].isdigit():
                        days = int(parts[2])

            if dry_run:
                self.send_message(f"🧪 <b>Starting dry-run</b> — looking back <b>{days} day(s)</b> (no uploads)")
                return "run_dry", days
            else:
                self.send_message(f"▶️ <b>Starting run</b> — looking back <b>{days} day(s)</b>...")
                return "run", days
        if cmd in ("status", "reset", "help", "backup", "stats"):
            return cmd, 0
        if cmd == "undo":
            return "undo_list", ""
        if cmd == "multi":
            days = config.LOOKBACK_DAYS
            if len(parts) > 1 and parts[1].isascii() and parts[1].isdigit():
                days = int(parts[1])
            return "multi", days
        self.send_message(
            f"❓ Unknown command <code>{cmd}</code>.\n"
            "Try /run, /run 30, /run --dry, /multi, /undo, /status, /stats, /reset, /backup, or /help."
        )
        return None

    def listen_for_command(self) -> tuple[str, object]:
        """
        Block until the authorised user sends a recognised command or taps an
        Undo button.  Returns (command, arg):

            ("run", days)            /run [N]
            ("run_dry", days)        /run --dry [N]
            ("status" | "reset" | "help", 0)
            ("undo_list", "")        /undo          -> list recent uploads
            ("undo_ask", id)         tapped "Undo this upload" -> ask to confirm
            ("undo_yes", id)         confirmed
            ("undo_no", id)          cancelled
            ("restore", (file_id, filename))  document upload for restore
        """
        # Don't send idle message - it's sent at startup in bot_mode()
        log.debug("Bot idle — waiting for /run command on Telegram.")

        while True:
            if self._queue:
                return self._queue.pop(0)
            try:
                resp = requests.get(
                    f"{self.base_url}/getUpdates",
                    params={"offset": self.offset, "timeout": 30},
                    timeout=35,
                )
                if resp.status_code != 200:
                    time.sleep(2)
                    continue
                for u in resp.json().get("result", []):
                    if isinstance(u, dict) and "update_id" in u:
                        self.offset = u["update_id"] + 1
                    result = self._interpret(u)
                    if result:
                        self._queue.append(result)
            except Exception as exc:
                log.warning("Bot idle poll error: %s", exc)
                time.sleep(2)
