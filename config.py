"""
config.py - All settings for the Zoom -> Google Drive uploader.

Secrets (Zoom credentials) are read from environment variables or from a local
`.env` file (see `.env.example`). Never hard-code secrets in this file.
Everything else (folders, keywords, tuning knobs) is edited right here.
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent

log = logging.getLogger("zoom_to_drive")

# Load a local .env file if python-dotenv is installed (it is in requirements.txt).
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env", override=False)
except ImportError:  # pragma: no cover - dotenv is optional
    pass


# --------------------------------------------------------------------------- #
# Zoom (Server-to-Server OAuth)
# --------------------------------------------------------------------------- #
ZOOM_ACCOUNT_ID = os.getenv("ZOOM_ACCOUNT_ID", "")
ZOOM_CLIENT_ID = os.getenv("ZOOM_CLIENT_ID", "")
ZOOM_CLIENT_SECRET = os.getenv("ZOOM_CLIENT_SECRET", "")

# --------------------------------------------------------------------------- #
# Telegram Settings
# --------------------------------------------------------------------------- #
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TELEGRAM_AUTHORIZED_USER_IDS = os.getenv("TELEGRAM_AUTHORIZED_USER_IDS", "")

_TELEGRAM_CHAT_ID_RE = re.compile(r"-?[1-9][0-9]*")
_TELEGRAM_USER_ID_RE = re.compile(r"[1-9][0-9]*")


def parse_telegram_chat_id(raw: object) -> int | None:
    """Parse a single numeric Telegram chat ID (positive private or negative group/supergroup)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw != 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _TELEGRAM_CHAT_ID_RE.fullmatch(cleaned):
            return int(cleaned)
    return None


def parse_telegram_user_id(raw: object) -> int | None:
    """Parse a single positive numeric Telegram user ID."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _TELEGRAM_USER_ID_RE.fullmatch(cleaned):
            return int(cleaned)
    return None


def validate_telegram_authorized_user_ids(raw: object) -> tuple[bool, frozenset[int], str | None]:
    """Validate and parse authorized Telegram user IDs, failing closed on empty or malformed input."""
    if raw is None or isinstance(raw, bool):
        return False, frozenset(), "TELEGRAM_AUTHORIZED_USER_IDS is missing."
    if isinstance(raw, int):
        if raw > 0:
            return True, frozenset({raw}), None
        return False, frozenset(), "TELEGRAM_AUTHORIZED_USER_IDS must contain positive numeric user IDs."
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return False, frozenset(), "TELEGRAM_AUTHORIZED_USER_IDS is empty."
        parsed: set[int] = set()
        for part in stripped.split(","):
            uid = parse_telegram_user_id(part)
            if uid is None:
                return (
                    False,
                    frozenset(),
                    f"Invalid entry {part.strip()!r}; expected comma-separated positive numeric Telegram user IDs.",
                )
            parsed.add(uid)
        return True, frozenset(parsed), None
    if isinstance(raw, (list, tuple, set, frozenset)):
        if not raw:
            return False, frozenset(), "TELEGRAM_AUTHORIZED_USER_IDS is empty."
        parsed = set()
        for item in raw:
            uid = parse_telegram_user_id(item)
            if uid is None:
                return (
                    False,
                    frozenset(),
                    f"Invalid entry {item!r}; expected positive numeric Telegram user IDs.",
                )
            parsed.add(uid)
        return True, frozenset(parsed), None
    return False, frozenset(), "TELEGRAM_AUTHORIZED_USER_IDS has an unsupported type."


def parse_telegram_authorized_user_ids(raw: object) -> frozenset[int]:
    """Return parsed authorized user IDs or an empty frozenset if missing or malformed."""
    valid, ids, _ = validate_telegram_authorized_user_ids(raw)
    return ids if valid else frozenset()

# Server-to-Server OAuth apps cannot use the "me" alias. Put the email address
# (or Zoom user ID) of the account whose cloud recordings should be processed.
ZOOM_USER_ID = os.getenv("ZOOM_USER_ID", "")

ZOOM_TOKEN_URL = "https://zoom.us/oauth/token"
ZOOM_API_BASE = "https://api.zoom.us/v2"

# How far back to look for recordings on each run (days). Zoom only allows a
# 30-day window per request; the script splits longer ranges automatically.
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "7"))

# Scheduled run configuration (cron-like)
# Format: "H:M" for daily runs at specific time (e.g., "02:00" for 2 AM)
# Set to empty string to disable scheduled runs
SCHEDULED_RUN_TIME = os.getenv("SCHEDULED_RUN_TIME", "")

# Timezone used when DISPLAYING start times and building Drive file names.
LOCAL_TIMEZONE = os.getenv("LOCAL_TIMEZONE", "Africa/Cairo")

# When a meeting has several MP4 files (speaker view, gallery view, screen
# share...), the first type found in this list is chosen. If none match, the
# largest MP4 is used.
PREFERRED_RECORDING_TYPES = [
    "shared_screen_with_speaker_view",
    "shared_screen_with_gallery_view",
    "active_speaker",
    "gallery_view",
    "shared_screen",
]


# --------------------------------------------------------------------------- #
# Google Drive
# --------------------------------------------------------------------------- #
# "oauth"           -> sign in once as YOUR Google user (recommended for folders
#                      in a normal "My Drive"; uses your storage quota).
# "service_account" -> only works if the folders live in a SHARED DRIVE. Service
#                      accounts have no storage quota of their own in My Drive.
GOOGLE_AUTH_MODE = os.getenv("GOOGLE_AUTH_MODE", "oauth").lower()

GOOGLE_OAUTH_CLIENT_FILE = Path(
    os.getenv("GOOGLE_OAUTH_CLIENT_FILE", BASE_DIR / "credentials.json")
)
GOOGLE_OAUTH_TOKEN_FILE = Path(
    os.getenv("GOOGLE_OAUTH_TOKEN_FILE", BASE_DIR / "token.json")
)
GOOGLE_SERVICE_ACCOUNT_FILE = Path(
    os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", BASE_DIR / "service_account.json")
)

# If JSON strings are passed as environment variables (e.g. on Railway/Cloud), write them to disk
def _write_env_json(env_key: str, file_path: Path):
    """Write a JSON env var to disk, normalizing it to remove control characters.

    Railway's raw editor and copy-paste can inject literal newlines inside the
    JSON string value, which makes json.loads() raise
    'Invalid control character at line 1 column N'. We fix this by:
      1. Stripping surrounding whitespace and quote wrappers.
      2. Removing all literal CR/LF/tab characters that appear OUTSIDE of
         proper JSON string escapes (i.e. bare control chars in the raw text).
      3. Parsing the JSON and re-dumping it so the file is always clean.
    We always overwrite (not skip-if-exists) so a previously corrupted file
    is self-healed on the next restart.
    """
    import json as _json
    val = os.getenv(env_key)
    if not val:
        return
    # Strip surrounding whitespace and stray quote wrappers added by Railway
    clean_val = val.strip().strip("'").strip('"').strip()
    # Remove bare (unescaped) ASCII control characters: \x00-\x1f except
    # legitimate JSON whitespace (\t \n \r) which json.loads handles fine.
    # We do a blanket removal of CR and LF because they must NEVER appear
    # literally inside a JSON string value (only as \n \r escapes).
    clean_val = clean_val.replace("\r", "").replace("\n", "").replace("\t", " ")
    try:
        parsed = _json.loads(clean_val)
        normalized = _json.dumps(parsed, ensure_ascii=False)
        file_path.write_text(normalized, encoding="utf-8")
    except Exception:
        # Last resort: write as-is and let the caller surface the error
        try:
            file_path.write_text(clean_val, encoding="utf-8")
        except Exception:
            pass

_write_env_json("GOOGLE_CREDENTIALS_JSON", GOOGLE_OAUTH_CLIENT_FILE)
# Still write the default one just in case (fallback to G10 token if available)
_write_env_json("GOOGLE_TOKEN_JSON", GOOGLE_OAUTH_TOKEN_FILE)
if not GOOGLE_OAUTH_TOKEN_FILE.exists() and os.getenv("GOOGLE_TOKEN_G10_JSON"):
    _write_env_json("GOOGLE_TOKEN_G10_JSON", GOOGLE_OAUTH_TOKEN_FILE)
_write_env_json("GOOGLE_SERVICE_ACCOUNT_JSON", GOOGLE_SERVICE_ACCOUNT_FILE)



# Full Drive scope covers both Drive operations and native Google Docs index API access
# with the existing per-Grade OAuth / service-account credentials.
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/drive"]

DOCX_INDEX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
GOOGLE_DOC_INDEX_MIME = "application/vnd.google-apps.document"
SUPPORTED_INDEX_MIMES = (DOCX_INDEX_MIME, GOOGLE_DOC_INDEX_MIME)
SUPPORTED_INDEX_TYPE_LABELS = {
    DOCX_INDEX_MIME: "binary_docx",
    GOOGLE_DOC_INDEX_MIME: "google_doc",
}


# --------------------------------------------------------------------------- #
# Folder routing rules
# --------------------------------------------------------------------------- #
# Keys ("1".."N") are what the user types in the terminal to override.
# Matching is case-insensitive, whole-word, and the LONGEST matching keyword
# across all folders wins.
FOLDERS: dict[str, dict] = {
    "1": {
        "name": "IGCSE",
        "code": "G10",
        "keywords": ["Private G10", "G10"],
        "token_env": "GOOGLE_TOKEN_G10_JSON",
        "token_file": BASE_DIR / "token_g10.json",
    },
    "2": {
        "name": "Pre-igcse",
        "code": "G9",
        "keywords": ["Pre-IGCSE", "Pre", "pre", "pre-", "Pre-"],
        "token_env": "GOOGLE_TOKEN_G9_JSON",
        "token_file": BASE_DIR / "token_g9.json",
    },
}

# Folder suggested when NO keyword matches. Change to any key above.
DEFAULT_FOLDER_KEY = "1"

# Write folder-specific tokens from env variables
for _f in FOLDERS.values():
    if "token_env" in _f and "token_file" in _f:
        _write_env_json(_f["token_env"], _f["token_file"])


# --------------------------------------------------------------------------- #
# Behaviour / tuning
# --------------------------------------------------------------------------- #
# Upload chunk size in MiB. Must be a multiple of 0.25 (256 KiB). Peak RAM use is
# roughly 2x this value. 16 is a good default; use 8 on very small machines.
UPLOAD_CHUNK_MB = int(os.getenv("UPLOAD_CHUNK_MB", "16"))
UPLOAD_CHUNK_SIZE = UPLOAD_CHUNK_MB * 1024 * 1024

# Retry policy for network errors, HTTP 429 and HTTP 5xx.
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "6"))
BACKOFF_BASE_SECONDS = float(os.getenv("BACKOFF_BASE_SECONDS", "2"))
BACKOFF_MAX_SECONDS = int(os.getenv("BACKOFF_MAX_SECONDS", "60"))
HTTP_TIMEOUT_SECONDS = int(os.getenv("HTTP_TIMEOUT_SECONDS", "120"))

# Zoom API rate limiting (calls per second)
ZOOM_RATE_LIMIT = float(os.getenv("ZOOM_RATE_LIMIT", "10"))

# If True, videos you skipped with 's' are not offered again on later runs.
# If False, they are shown again until uploaded (until they leave the lookback window).
REMEMBER_SKIPPED = True

# State persistence is explicit: a directory existing inside a container is NOT a persistent volume.
# Set DATA_DIR to a mounted durable path (for example /app/data) only after attaching storage.
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR)))
# Ensure DATA_DIR exists
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "processed.json"
UNDO_FILE = DATA_DIR / "undo_history.json"
REQUIRE_PERSISTENT_STORAGE = os.getenv("REQUIRE_PERSISTENT_STORAGE", "false").lower() in ("1", "true", "yes")


def _read_linux_nonroot_mounts() -> Optional[dict[str, str]]:
    """Return {mount_point: fs_type} from /proc/self/mountinfo for non-root mounts, or None if unavailable."""
    mountinfo = Path("/proc/self/mountinfo")
    if not mountinfo.is_file():
        return None
    mounts: dict[str, str] = {}
    try:
        for line in mountinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if " - " not in line:
                continue
            pre, post = line.split(" - ", 1)
            pre_parts = pre.split()
            post_parts = post.split()
            if len(pre_parts) < 5 or not post_parts:
                continue
            mount_point = pre_parts[4].encode("utf-8").decode("unicode_escape")
            fs_type = post_parts[0]
            if mount_point and mount_point != "/":
                mounts[mount_point] = fs_type
    except OSError:
        return None
    return mounts


def _is_persistent_mount(target_dir: Path) -> tuple[bool, str]:
    """Verify whether target_dir is backed by an explicit persistent mount rather than container rootfs/tmpfs."""
    resolved = target_dir.resolve()
    candidates = [target_dir]
    cur = resolved
    while cur != cur.parent:
        if cur not in candidates:
            candidates.append(cur)
        cur = cur.parent

    linux_mounts = _read_linux_nonroot_mounts()
    if linux_mounts is not None:
        for candidate in candidates:
            fs_type = linux_mounts.get(str(candidate))
            if fs_type is not None:
                if fs_type == "tmpfs":
                    return False, f"DATA_DIR {target_dir} sits on ephemeral tmpfs ({candidate}), not persistent disk."
                return True, f"Mounted persistent filesystem ({fs_type}) at {candidate}"
    for candidate in candidates:
        if os.path.ismount(str(candidate)):
            return True, f"Mounted filesystem at {candidate}"
    return (
        False,
        f"DATA_DIR {target_dir} is not a mounted persistent disk/volume (REQUIRE_PERSISTENT_STORAGE is enabled).",
    )


def verify_persistent_storage(
    data_dir: Optional[Path] = None,
    require_mount: Optional[bool] = None,
) -> tuple[bool, str]:
    """Verify that DATA_DIR exists, is writable with atomic os.replace, and is mounted when required."""
    target_dir = Path(data_dir) if data_dir is not None else DATA_DIR
    enforce_mount = REQUIRE_PERSISTENT_STORAGE if require_mount is None else bool(require_mount)

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        if not target_dir.is_dir():
            return False, f"DATA_DIR {target_dir} is not a directory."
    except OSError as exc:
        return False, f"Cannot prepare DATA_DIR {target_dir}: {exc}"

    if enforce_mount:
        mounted, mount_msg = _is_persistent_mount(target_dir)
        if not mounted:
            return False, mount_msg

    probe_src = target_dir / f".storage_probe_src.{uuid.uuid4().hex[:8]}"
    probe_dst = target_dir / f".storage_probe_dst.{uuid.uuid4().hex[:8]}"
    try:
        with open(probe_src, "wb") as fh:
            fh.write(b"ok")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(probe_src, probe_dst)
        if probe_dst.read_bytes() != b"ok":
            return False, f"Storage probe verification mismatch in {target_dir}."
        return True, f"OK ({target_dir})"
    except OSError as exc:
        return False, f"Storage at {target_dir} is not writable/atomic: {exc}"
    finally:
        for p in (probe_src, probe_dst):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

# /undo moves the uploaded video to the Drive Bin (recoverable for 30 days).
# Set UNDO_DELETE_PERMANENTLY=1 to delete it for good and free the space at once.
UNDO_DELETE_PERMANENTLY_REQUESTED = os.getenv("UNDO_DELETE_PERMANENTLY", "0") == "1"
UNDO_PERMANENT_DELETE_CONFIRM = os.getenv("UNDO_PERMANENT_DELETE_CONFIRM", "")
UNDO_DELETE_PERMANENTLY = (
    UNDO_DELETE_PERMANENTLY_REQUESTED
    and UNDO_PERMANENT_DELETE_CONFIRM == "I_UNDERSTAND_PERMANENT_DELETE"
)
# Keep this secret only in deployment secrets, outside backups and Undo JSON files.
UNDO_OWNERSHIP_HMAC_SECRET = os.getenv("UNDO_OWNERSHIP_HMAC_SECRET", "")
UNDO_HMAC_MIN_BYTES = 32
_UNDO_HMAC_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_KNOWN_WEAK_HMAC_SECRETS = frozenset({
    "replace_with_a_long_random_secret",
    "replace_with_64_hex_char_random_secret",
    "0123456789abcdef" * 4,
    "abcdef0123456789" * 4,
    "fedcba9876543210" * 4,
})
_WEAK_HMAC_SUBSTRINGS = (
    "replace_with",
    "your_",
    "example",
    "changeme",
    "placeholder",
    "dummy",
    "sample",
)


def _has_weak_secret_pattern(cleaned_lower: str, key_bytes: bytes) -> bool:
    """Reject degenerate, shifted sequential, or repetitively patterned byte sequences.

    Note: this is a weak-pattern heuristic rather than a mathematical guarantee of entropy;
    generate production secrets using ``secrets.token_hex(32)``.
    """
    if len(set(key_bytes)) < 12:
        return True
    deltas = {(key_bytes[i] - key_bytes[i - 1]) % 256 for i in range(1, len(key_bytes))}
    if len(deltas) <= 2:
        return True
    return any(
        len(cleaned_lower) % unit == 0 and cleaned_lower == cleaned_lower[:unit] * (len(cleaned_lower) // unit)
        for unit in (2, 4, 8, 16)
    )


def validate_undo_ownership_hmac_secret(raw: object) -> tuple[bool, Optional[bytes], str]:
    """Perform format (>= 64 hex chars / 32 bytes) and weak-pattern validation on UNDO_OWNERSHIP_HMAC_SECRET.

    Required provisioning method: ``python -c "import secrets; print(secrets.token_hex(32))"``.
    Runtime checks enforce format and known-weak/sequential pattern rejection, not formal entropy proof.
    """
    if not isinstance(raw, str) or not raw.strip():
        return False, None, "UNDO_OWNERSHIP_HMAC_SECRET is missing or empty."
    if raw != raw.strip():
        return False, None, "UNDO_OWNERSHIP_HMAC_SECRET must not contain surrounding whitespace."
    cleaned = raw
    cleaned_lower = cleaned.lower()
    if cleaned_lower in _KNOWN_WEAK_HMAC_SECRETS or any(sub in cleaned_lower for sub in _WEAK_HMAC_SUBSTRINGS):
        return False, None, "UNDO_OWNERSHIP_HMAC_SECRET uses a known placeholder or example value."
    if not _UNDO_HMAC_HEX_RE.fullmatch(cleaned):
        return (
            False,
            None,
            "UNDO_OWNERSHIP_HMAC_SECRET must be strictly hex-encoded (>= 64 hexadecimal characters).",
        )
    if len(cleaned) % 2 != 0:
        return False, None, "UNDO_OWNERSHIP_HMAC_SECRET has an odd number of hexadecimal characters."
    if len(cleaned) < UNDO_HMAC_MIN_BYTES * 2:
        return (
            False,
            None,
            f"UNDO_OWNERSHIP_HMAC_SECRET is too short ({len(cleaned)} hex chars; "
            f"requires at least {UNDO_HMAC_MIN_BYTES * 2} hex chars / {UNDO_HMAC_MIN_BYTES} bytes).",
        )
    key_bytes = bytes.fromhex(cleaned)
    if _has_weak_secret_pattern(cleaned_lower, key_bytes):
        return False, None, "UNDO_OWNERSHIP_HMAC_SECRET matches a weak, sequential, or trivial byte pattern."
    return True, key_bytes, "OK"


def parse_undo_ownership_hmac_secret(raw: object) -> Optional[bytes]:
    """Return validated HMAC key bytes, or None if missing, malformed, placeholder, or weak."""
    ok, key_bytes, _ = validate_undo_ownership_hmac_secret(raw)
    return key_bytes if ok else None


def is_permanent_undo_delete_enabled() -> bool:
    """Return True only when permanent Undo deletion and its explicit confirmation gate are enabled."""
    if UNDO_DELETE_PERMANENTLY_REQUESTED and UNDO_PERMANENT_DELETE_CONFIRM != "I_UNDERSTAND_PERMANENT_DELETE":
        return False
    return bool(UNDO_DELETE_PERMANENTLY)
if UNDO_DELETE_PERMANENTLY_REQUESTED and not UNDO_DELETE_PERMANENTLY:
    log.warning(
        "Permanent Undo deletion was requested but the explicit confirmation is missing; "
        "Undo will move owned videos to the Drive Bin instead."
    )

# Operator-verified mapping only. Never infer folder or index IDs from Grade roots.
# Keep existing schema without extra routing variables; each index_file_id is auto-detected
# from Drive metadata as native Google Docs or binary DOCX.
# JSON schema: {"G9":{"1":{"folder_id":"...","index_file_id":"...","name":"..."}},
#               "G10":{"1":{"folder_id":"...","index_file_id":"...","name":"..."}}}
import json as _json
_part_routing_raw = os.getenv("PART_ROUTING_JSON", "").strip()
try:
    PART_ROUTING = _json.loads(_part_routing_raw) if _part_routing_raw else {}
    if not isinstance(PART_ROUTING, dict):
        raise ValueError("PART_ROUTING_JSON must be a JSON object")
except (ValueError, TypeError) as exc:
    raise ValueError(f"Invalid PART_ROUTING_JSON: {exc}") from exc
LOG_FILE = DATA_DIR / "zoom_to_drive.log"

# Log level: DEBUG, INFO, WARNING, ERROR, CRITICAL
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# Recording size filters (in MB)
# Set MIN_RECORDING_SIZE_MB to skip recordings smaller than this size
# Set MAX_RECORDING_SIZE_MB to skip recordings larger than this size
# Set to 0 or empty to disable the filter
MIN_RECORDING_SIZE_MB = int(os.getenv("MIN_RECORDING_SIZE_MB", "0"))
MAX_RECORDING_SIZE_MB = int(os.getenv("MAX_RECORDING_SIZE_MB", "0"))

# Recording metadata extraction
# Set to True to enable participant data fetching from Zoom API
FETCH_PARTICIPANTS = os.getenv("FETCH_PARTICIPANTS", "true").lower() == "true"

# Set to True to enable video metadata extraction (resolution, bitrate) using FFmpeg
# Requires FFmpeg binary to be installed on the system
ENABLE_VIDEO_METADATA = os.getenv("ENABLE_VIDEO_METADATA", "true").lower() == "true"

# Set to True to enable thumbnail generation from recordings using FFmpeg
# Requires FFmpeg binary to be installed on the system
ENABLE_THUMBNAILS = os.getenv("ENABLE_THUMBNAILS", "true").lower() == "true"

# Time offset in seconds to capture thumbnail frame (default: 2.0)
THUMBNAIL_TIME_OFFSET = float(os.getenv("THUMBNAIL_TIME_OFFSET", "2.0"))


# --------------------------------------------------------------------------- #
# FFmpeg Availability Check
# --------------------------------------------------------------------------- #
def check_ffmpeg_available() -> bool:
    """Check if FFmpeg is available on the system."""
    try:
        import subprocess
        result = subprocess.run(["ffmpeg", "-version"],
                                capture_output=True,
                                timeout=5)
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False

_FFMPEG_AVAILABLE = check_ffmpeg_available()

# Disable features if FFmpeg not available
if not _FFMPEG_AVAILABLE:
    if ENABLE_VIDEO_METADATA or ENABLE_THUMBNAILS:
        log.warning("FFmpeg not found. Disabling ENABLE_VIDEO_METADATA and ENABLE_THUMBNAILS.")
        ENABLE_VIDEO_METADATA = False
        ENABLE_THUMBNAILS = False

# Telegram webhook settings
# Set to True to use webhooks instead of polling (requires public HTTPS endpoint)
TELEGRAM_USE_WEBHOOK = os.getenv("TELEGRAM_USE_WEBHOOK", "false").lower() == "true"

# Webhook URL (required if webhook enabled)
# Format: https://your-domain.com/webhook/<bot_token>
TELEGRAM_WEBHOOK_URL = os.getenv("TELEGRAM_WEBHOOK_URL", "")

# Optional secret token for webhook security validation
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")

# Webhook server configuration (defaults to Render/Railway PORT if available, else WEBHOOK_PORT or 8443)
WEBHOOK_PORT = int(os.getenv("PORT", os.getenv("WEBHOOK_PORT", "8443")))
# Intentional container ingress bind so Render/Docker port forwarding reaches health/webhook endpoints.
WEBHOOK_HOST = os.getenv("WEBHOOK_HOST", "0.0.0.0")  # nosec B104


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_part_routing_config() -> list[str]:
    """Validate explicit Grade/Part folder and index mappings (Google Docs or DOCX) without fallbacks."""
    problems: list[str] = []
    configured_index_ids: set[str] = set()
    configured_folder_ids: dict[str, str] = {}
    for grade in ("G9", "G10"):
        parts = PART_ROUTING.get(grade, {})
        if not isinstance(parts, dict) or not parts:
            problems.append(
                f"Missing PART_ROUTING_JSON mapping for {grade}. Configure verified Part folder_id and index_file_id values before running uploads."
            )
            continue
        numeric_parts = []
        for part_key, destination in parts.items():
            if not str(part_key).isdigit() or int(part_key) < 1:
                problems.append(f"{grade} has invalid Part key {part_key!r}; use positive integer strings.")
                continue
            numeric_parts.append(int(part_key))
            if not isinstance(destination, dict):
                problems.append(f"{grade} Part {part_key} must be a JSON object.")
                continue
            for field in ("folder_id", "index_file_id"):
                value = str(destination.get(field, "")).strip()
                if not value or value.startswith("YOUR_"):
                    problems.append(f"{grade} Part {part_key} is missing a verified {field}.")
            folder_id = str(destination.get("folder_id", "")).strip()
            if folder_id and not folder_id.startswith("YOUR_"):
                location = f"{grade} Part {part_key}"
                owner = configured_folder_ids.get(folder_id)
                if owner and owner != location:
                    problems.append(f"Drive folder ID is reused by {owner} and {location}.")
                configured_folder_ids[folder_id] = location
            index_id = str(destination.get("index_file_id", "")).strip()
            if index_id:
                if index_id in configured_index_ids:
                    problems.append(f"Duplicate recording index file ID configured: {index_id}.")
                configured_index_ids.add(index_id)
        if numeric_parts:
            expected = list(range(1, max(numeric_parts) + 1))
            if sorted(set(numeric_parts)) != expected:
                problems.append(f"{grade} Part routing must be contiguous from Part 1; missing Part keys detected.")
    return problems


def validate_config(need_google: bool = True) -> None:
    """Raise ValueError with a readable message if something is misconfigured."""
    problems: list[str] = []

    # Zoom credentials
    for name in ("ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET", "ZOOM_USER_ID"):
        if not globals().get(name):
            problems.append(f"Missing Zoom credential: {name} (set it in .env or Railway Variables).")

    # Telegram credentials & authorization
    if not globals().get("TELEGRAM_BOT_TOKEN"):
        problems.append("Missing Telegram credential: TELEGRAM_BOT_TOKEN (set it in .env or Railway Variables).")
    chat_id_raw = globals().get("TELEGRAM_CHAT_ID", "")
    if chat_id_raw is None or not str(chat_id_raw).strip():
        problems.append("Missing Telegram credential: TELEGRAM_CHAT_ID (set it in .env or Railway Variables).")
    elif parse_telegram_chat_id(chat_id_raw) is None:
        problems.append("Invalid TELEGRAM_CHAT_ID: must be a non-zero numeric Telegram chat ID.")

    auth_valid, _, auth_err = validate_telegram_authorized_user_ids(
        globals().get("TELEGRAM_AUTHORIZED_USER_IDS", "")
    )
    if not auth_valid:
        if auth_err in ("TELEGRAM_AUTHORIZED_USER_IDS is missing.", "TELEGRAM_AUTHORIZED_USER_IDS is empty."):
            problems.append(
                "Missing Telegram authorization setting: TELEGRAM_AUTHORIZED_USER_IDS "
                "(set one or more comma-separated numeric user IDs)."
            )
        else:
            problems.append(f"Invalid TELEGRAM_AUTHORIZED_USER_IDS: {auth_err}")

    raw_hmac = globals().get("UNDO_OWNERSHIP_HMAC_SECRET", "")
    hmac_valid, _, hmac_err = validate_undo_ownership_hmac_secret(raw_hmac)
    if need_google and not hmac_valid:
        problems.append(
            f"Invalid UNDO_OWNERSHIP_HMAC_SECRET: {hmac_err} "
            "(generate 64 hex chars with `python -c \"import secrets; print(secrets.token_hex(32))\"`; never store it in backups)."
        )
    elif isinstance(raw_hmac, str) and raw_hmac.strip() and not hmac_valid:
        problems.append(f"Invalid UNDO_OWNERSHIP_HMAC_SECRET: {hmac_err}")

    if LOOKBACK_DAYS < 1:
        problems.append("LOOKBACK_DAYS must be >= 1. (Recommended: 7-30 days)")
    if UPLOAD_CHUNK_SIZE % (256 * 1024) != 0 or UPLOAD_CHUNK_SIZE <= 0:
        problems.append("UPLOAD_CHUNK_MB must be a positive multiple of 0.25. (Recommended: 8-16 MB)")
    if DEFAULT_FOLDER_KEY not in FOLDERS:
        problems.append(f"DEFAULT_FOLDER_KEY {DEFAULT_FOLDER_KEY!r} is not in FOLDERS. (Check config.py FOLDERS dict)")
    # FOLDERS holds Grade-level OAuth/token routing only. Historical g9/g10
    # IDs are not assumed to be Drive roots or Part folders.
    for key, folder in FOLDERS.items():
        if not folder.get("name") or not folder.get("code"):
            problems.append(f"Grade account {key} needs both name and code.")
    problems.extend(validate_part_routing_config())
    if need_google:
        if GOOGLE_AUTH_MODE == "oauth":
            has_folder_tokens = any(f.get("token_file") and Path(f["token_file"]).exists() for f in FOLDERS.values())
            if not GOOGLE_OAUTH_CLIENT_FILE.exists() and not GOOGLE_OAUTH_TOKEN_FILE.exists() and not has_folder_tokens:
                problems.append(
                    f"OAuth client file not found: {GOOGLE_OAUTH_CLIENT_FILE} "
                    "(download it from Google Cloud Console and save as credentials.json)."
                )
        elif GOOGLE_AUTH_MODE == "service_account":
            if not GOOGLE_SERVICE_ACCOUNT_FILE.exists():
                problems.append(f"Service account key not found: {GOOGLE_SERVICE_ACCOUNT_FILE}")
        else:
            problems.append("GOOGLE_AUTH_MODE must be 'oauth' or 'service_account'.")

    # Check for keyword conflicts
    keyword_map: dict[str, str] = {}
    for key, folder in FOLDERS.items():
        for kw in folder.get("keywords", []):
            kw_lower = kw.strip().lower()
            if kw_lower in keyword_map and keyword_map[kw_lower] != key:
                problems.append(
                    f"Keyword conflict: '{kw}' is used in both folder '{keyword_map[kw_lower]}' and '{key}'."
                )
            keyword_map[kw_lower] = key

    # Validate timezone
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(LOCAL_TIMEZONE)
    except Exception:
        problems.append(f"Invalid LOCAL_TIMEZONE: {LOCAL_TIMEZONE}")

    # Validate size filters
    if MIN_RECORDING_SIZE_MB < 0:
        problems.append("MIN_RECORDING_SIZE_MB must be >= 0.")
    if MAX_RECORDING_SIZE_MB < 0:
        problems.append("MAX_RECORDING_SIZE_MB must be >= 0.")
    if MIN_RECORDING_SIZE_MB > 0 and MAX_RECORDING_SIZE_MB > 0 and MIN_RECORDING_SIZE_MB > MAX_RECORDING_SIZE_MB:
        problems.append("MIN_RECORDING_SIZE_MB cannot be greater than MAX_RECORDING_SIZE_MB.")

    # Validate retry policy
    if MAX_RETRIES < 0:
        problems.append("MAX_RETRIES must be >= 0.")
    if BACKOFF_BASE_SECONDS < 0:
        problems.append("BACKOFF_BASE_SECONDS must be >= 0.")
    if BACKOFF_MAX_SECONDS < 0:
        problems.append("BACKOFF_MAX_SECONDS must be >= 0.")
    if HTTP_TIMEOUT_SECONDS < 1:
        problems.append("HTTP_TIMEOUT_SECONDS must be >= 1.")
    if ZOOM_RATE_LIMIT <= 0:
        problems.append("ZOOM_RATE_LIMIT must be > 0.")

    # Validate webhook configuration
    if TELEGRAM_USE_WEBHOOK and not TELEGRAM_WEBHOOK_URL:
        problems.append("TELEGRAM_USE_WEBHOOK is True but TELEGRAM_WEBHOOK_URL is not set.")
    # Telegram requires public webhook URL port to be 80, 88, 443, or 8443.
    # Behind a reverse proxy (e.g. Render, Railway, cloud containers), the internal listening port can be any port.
    if not (os.getenv("RENDER") or os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("PORT")):
        if WEBHOOK_PORT not in (80, 88, 443, 8443):
            problems.append("WEBHOOK_PORT must be one of: 80, 88, 443, 8443 (Telegram requirement).")
    if THUMBNAIL_TIME_OFFSET < 0:
        problems.append("THUMBNAIL_TIME_OFFSET must be >= 0.")

    if REQUIRE_PERSISTENT_STORAGE:
        storage_ok, storage_msg = verify_persistent_storage(DATA_DIR, require_mount=True)
        if not storage_ok:
            problems.append(f"Persistent storage verification failed: {storage_msg}")

    # Warn if FFmpeg is missing but features are enabled (not an error, just a warning)
    if not _FFMPEG_AVAILABLE and (ENABLE_VIDEO_METADATA or ENABLE_THUMBNAILS):
        log.warning("FFmpeg is not available on this system. Video metadata and thumbnail features will be disabled.")

    if problems:
        raise ValueError("Configuration problems:\n  - " + "\n  - ".join(problems))
