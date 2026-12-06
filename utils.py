import json
import logging
import os
import random
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterator, Optional

import config
from models import Recording

log = logging.getLogger("zoom_to_drive")

_STATE_IO_LOCK_GUARD = threading.Lock()
_STATE_IO_LOCKS: dict[str, threading.RLock] = {}


def get_state_io_lock(directory: Path) -> threading.RLock:
    """Return a shared reentrant lock serializing state/undo/restore I/O within a directory."""
    key = str(directory.resolve())
    with _STATE_IO_LOCK_GUARD:
        lock = _STATE_IO_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_IO_LOCKS[key] = lock
        return lock


def atomic_write_json(target_path: Path, data: object) -> None:
    """Atomically write JSON data to target_path under the shared directory lock."""
    with get_state_io_lock(target_path.parent):
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = target_path.with_name(f".{target_path.name}.tmp.{uuid.uuid4().hex[:8]}")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


class SingleInstanceError(RuntimeError):
    """Raised when another bot process already owns DATA_DIR."""


def _acquire_os_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt  # pylint: disable=import-error
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl  # pylint: disable=import-error
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt  # pylint: disable=import-error
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl  # pylint: disable=import-error
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def single_instance_lock(directory: Path, name: str = ".bot_runtime.lock") -> Iterator[Path]:
    """Acquire a non-blocking exclusive OS file lock preventing concurrent bot processes on directory."""
    resolved = directory.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    lock_path = resolved / name
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            _acquire_os_lock(fd)
            locked = True
        except OSError as exc:
            raise SingleInstanceError(
                f"Another zoom-drive process already holds the state lock at {lock_path}; "
                "run only a single process per DATA_DIR."
            ) from exc
        os.lseek(fd, 0, os.SEEK_SET)
        payload = f"pid={os.getpid()}\n".encode("ascii")
        os.write(fd, payload)
        os.ftruncate(fd, len(payload))
        yield lock_path
    finally:
        if locked:
            _release_os_lock(fd)
        os.close(fd)

def setup_logging() -> None:
    """Configure logging with console and rotating file handlers.

    Log level is controlled by LOG_LEVEL environment variable (default: INFO).
    """
    # Get log level from config, default to INFO
    log_level_str = getattr(config, 'LOG_LEVEL', 'INFO')
    log_level = getattr(logging, log_level_str.upper(), logging.INFO)

    log.setLevel(log_level)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    # Console handler - use the configured log level
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(log_level)
    console.setFormatter(fmt)

    # Use RotatingFileHandler to prevent log file from growing indefinitely
    # Keep 10 files of 10MB each (100MB total)
    # File handler always logs at DEBUG level for troubleshooting
    file_handler = RotatingFileHandler(
        config.LOG_FILE,
        maxBytes=10 * 1024 * 1024,  # 10MB
        backupCount=10,
        encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    log.addHandler(console)
    log.addHandler(file_handler)
def backoff_sleep(attempt: int, retry_after: Optional[float] = None) -> None:
    """Sleep with exponential backoff for retry attempts.

    Args:
        attempt: Current retry attempt number (1-indexed)
        retry_after: Optional Retry-After header value in seconds
    """
    if retry_after and retry_after > 0:
        delay = min(retry_after, 300)
    else:
        delay = min(config.BACKOFF_MAX_SECONDS, config.BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
    delay += random.uniform(0, 1)
    log.warning("Retrying in %.1fs (attempt %d)", delay, attempt)
    time.sleep(delay)

def human_size(num_bytes: Optional[int]) -> str:
    """Convert byte count to human-readable string.

    Args:
        num_bytes: Number of bytes to convert

    Returns:
        Human-readable string (e.g., "1.5 MB", "500 B")
    """
    if not num_bytes:
        return "unknown size"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"

def human_duration(minutes: Optional[float]) -> str:
    """Convert minutes to human-readable duration string.

    Args:
        minutes: Duration in minutes

    Returns:
        Human-readable string (e.g., "1h 30m", "45m")
    """
    if minutes is None:
        return "unknown"
    total = int(round(minutes))
    hours, mins = divmod(total, 60)
    return f"{hours}h {mins:02d}m" if hours else f"{mins}m"

def parse_zoom_time(value: Optional[str]) -> Optional[datetime]:
    """Parse Zoom API timestamp string to datetime object.

    Args:
        value: ISO 8601 timestamp string (may end with 'Z')

    Returns:
        Parsed datetime with UTC timezone, or None if parsing fails
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def build_drive_filename(rec: Recording, course_code: str, session_num: int) -> str:
    """Build standardized filename for Drive upload.

    Args:
        rec: Recording object with metadata
        course_code: Course code (e.g., "G10", "G9")
        session_num: Session number

    Returns:
        Filename in format: GMTYYYYMMDD_COURSE_S##.mp4
    """
    if rec.start_time:
        date_str = rec.start_time.astimezone(timezone.utc).strftime("%Y%m%d")
    else:
        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"GMT{date_str}_{course_code}_S{session_num}.mp4"


def notify_manual_reconciliation(bot, rec: Recording, state_store) -> None:
    """Notify operator via Telegram when manual_reconciliation blocks automatic re-upload."""
    entry_info = state_store.get(rec.key) or {}
    reason = entry_info.get("_manual_reconciliation_reason") or (
        "legacy restored record lacks verified destination and session"
    )
    bot.send_message(
        f"🛡️ <b>Manual reconciliation required:</b> <code>{rec.topic}</code>\n"
        f"Reason: {reason}. Automatic re-upload was blocked."
    )
    log.warning(
        "Blocked automatic re-upload for manual_reconciliation recording %s: %s",
        rec.key,
        reason,
    )
