import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, TYPE_CHECKING
import requests
import urllib3
import httplib2
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials as UserCredentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaUpload

import config
from models import ZoomError, Recording
from undo_ownership import (
    DESTINATION_FOLDER_KEY,
    DRIVE_FILE_METADATA_FIELDS,
    OPERATION_ID_KEY,
    OWNERSHIP_MARKER_KEY,
    OWNERSHIP_MARKER_VALUE,
    build_drive_app_properties,
    create_ownership_proof,
)
from utils import backoff_sleep, build_drive_filename, human_size
from zoom_api import ZoomClient

if TYPE_CHECKING:
    from telegram_bot import TelegramBot

log = logging.getLogger("zoom_to_drive")

def _load_google_credentials(folder: Optional[dict] = None):
    scopes = config.GOOGLE_SCOPES
    if config.GOOGLE_AUTH_MODE == "service_account":
        return service_account.Credentials.from_service_account_file(
            str(config.GOOGLE_SERVICE_ACCOUNT_FILE), scopes=scopes
        )

    # Use folder-specific token if provided, else fallback to default
    if folder and "token_file" in folder:
        token_path = folder["token_file"]
    else:
        token_path = config.GOOGLE_OAUTH_TOKEN_FILE

    creds = None
    if token_path.exists():
        try:
            creds = UserCredentials.from_authorized_user_file(str(token_path), scopes)
        except (ValueError, json.JSONDecodeError) as exc:
            log.warning("Token file %s is invalid (%s) — deleting and attempting to re-create.", token_path, exc)
            try:
                token_path.unlink(missing_ok=True)
            except OSError:
                pass
            
            env_key = folder["token_env"] if folder and "token_env" in folder else "GOOGLE_TOKEN_JSON"
            config._write_env_json(env_key, token_path)
            if token_path.exists():
                try:
                    creds = UserCredentials.from_authorized_user_file(str(token_path), scopes)
                except (ValueError, json.JSONDecodeError):
                    creds = None

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(GoogleAuthRequest())
            token_path.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except RefreshError as exc:
            log.warning("Token refresh failed: %s", exc)

    # Check if we're in a server environment (no display)
    import os
    import sys
    # Only skip browser auth if explicitly in Render/Railway/Vercel or headless server
    if os.environ.get('RENDER') or os.environ.get('RAILWAY_ENVIRONMENT') or os.environ.get('VERCEL') or os.environ.get('SERVER_MODE'):
        # Server environment - don't try interactive auth
        raise RuntimeError(
            f"Google Drive token not found or invalid for {token_path.name}. "
            "Please ensure the token is provided via environment variable "
            f"(e.g., {folder.get('token_env') if folder and 'token_env' in folder else 'GOOGLE_TOKEN_JSON'}) "
            "or run 'python auth_all.py' locally to generate the token file."
        )

    # Local development - use interactive browser auth
    flow = InstalledAppFlow.from_client_secrets_file(str(config.GOOGLE_OAUTH_CLIENT_FILE), scopes)
    creds = flow.run_local_server(port=8080)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    return creds

def get_drive_service(folder: Optional[dict] = None):
    creds = _load_google_credentials(folder)
    http = AuthorizedHttp(creds, httplib2.Http())
    return build("drive", "v3", http=http, cache_discovery=False)


def get_docs_service(folder: Optional[dict] = None):
    """Build a native Google Docs API v1 client reusing the existing Drive credentials."""
    creds = _load_google_credentials(folder)
    http = AuthorizedHttp(creds, httplib2.Http())
    return build("docs", "v1", http=http, cache_discovery=False)

def preflight_check_folders(drive) -> None:
    """Check only explicit Grade/Part folders; never infer Grade roots from legacy IDs."""
    for grade, parts in config.PART_ROUTING.items():
        for part_number, destination in parts.items():
            folder_id = destination.get("folder_id") if isinstance(destination, dict) else None
            if not folder_id:
                continue
            try:
                meta = drive.files().get(
                    fileId=folder_id, fields="id,name,mimeType,trashed", supportsAllDrives=True
                ).execute(num_retries=3)
                if meta.get("mimeType") != "application/vnd.google-apps.folder" or meta.get("trashed"):
                    print(f"  ! {grade} Part {part_number}: configured ID is not a live Drive folder.")
            except HttpError as exc:
                print(f"  ! {grade} Part {part_number}: cannot access configured folder (HTTP {exc.resp.status}).")
def create_folder_if_missing(drive, parent_id: str, folder_name: str) -> str:
    """Create a folder in Drive if it doesn't exist.
    
    Args:
        drive: Drive service instance
        parent_id: Parent folder ID
        folder_name: Name of the folder to create
    
    Returns:
        Folder ID (existing or newly created)
    """
    # Check if folder already exists
    existing = drive_file_exists(drive, parent_id, folder_name)
    if existing:
        log.info("Folder %s already exists in parent %s", folder_name, parent_id)
        return existing
    
    # Create the folder
    folder_metadata = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_id]
    }
    
    try:
        result = drive.files().create(
            body=folder_metadata,
            fields="id",
            supportsAllDrives=True
        ).execute(num_retries=3)
        log.info("Created folder %s with ID %s", folder_name, result.get("id"))
        return result.get("id")
    except HttpError as exc:
        log.error("Failed to create folder %s: %s", folder_name, exc)
        raise

def drive_file_exists(drive, folder_id: str, name: str) -> Optional[str]:
    safe = name.replace("\\", "\\\\").replace("'", "\\'")
    query = f"name = '{safe}' and '{folder_id}' in parents and trashed = false"
    result = drive.files().list(
        q=query, fields="files(id,name)", pageSize=1, supportsAllDrives=True, includeItemsFromAllDrives=True
    ).execute(num_retries=3)
    files = result.get("files", [])
    return files[0]["id"] if files else None

def find_file(drive, folder_id: str, name: str) -> Optional[dict]:
    """Find one exact-name file; reject duplicate matches instead of choosing arbitrarily."""
    safe = name.replace("\\", "\\\\").replace("'", "\\'")
    query = f"name = '{safe}' and '{folder_id}' in parents and trashed = false"
    result = drive.files().list(
        q=query, fields=f"files({DRIVE_FILE_METADATA_FIELDS})", pageSize=2,
        supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute(num_retries=3)
    files = result.get("files", [])
    if len(files) > 1:
        raise RuntimeError(f"Multiple Drive files named {name!r} exist in destination {folder_id}; refusing ambiguous upload.")
    return files[0] if files else None

def get_next_session_number(drive, folder_id: str) -> int:
    """Legacy single-folder helper with pagination and fail-closed semantics."""
    if drive is None:
        raise RuntimeError("Google Drive is required to determine the next Session number.")
    query = f"'{folder_id}' in parents and trashed = false"
    numbers = []
    page_token = None
    while True:
        result = drive.files().list(
            q=query, fields="nextPageToken,files(name)", pageSize=1000,
            pageToken=page_token, supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute(num_retries=3)
        for item in result.get("files", []):
            match = re.search(r"_S(\d+)\.mp4$", item.get("name", ""), re.IGNORECASE)
            if match:
                numbers.append(int(match.group(1)))
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return max(numbers, default=0) + 1
class ZoomStreamMedia(MediaUpload):
    def __init__(self, zoom: ZoomClient, url: str, size: int, chunksize: int, mimetype: str = "video/mp4"):
        self._zoom = zoom
        self._url = url
        self._size = size
        self._chunksize = chunksize
        self._mimetype = mimetype
        self._resp: Optional[requests.Response] = None
        self._pos = 0

    def chunksize(self) -> int:
        return self._chunksize

    def mimetype(self) -> str:
        return self._mimetype

    def size(self) -> int:
        return self._size

    def resumable(self) -> bool:
        return True

    def has_stream(self) -> bool:
        return False

    def getbytes(self, begin: int, length: int) -> bytes:
        length = min(length, self._size - begin)
        if length <= 0:
            return b""
        if self._resp is None or begin != self._pos:
            self._reopen(begin)

        buf = bytearray(length)
        view = memoryview(buf)
        got = 0
        try:
            while got < length:
                n = self._resp.raw.readinto(view[got:])
                if not n:
                    break
                got += n
        except (urllib3.exceptions.HTTPError, requests.RequestException, OSError) as exc:
            self.close()
            raise ConnectionError(f"Zoom download interrupted: {exc}") from exc

        if got < length:
            self.close()
            raise ConnectionError("Zoom stream ended early.")
        self._pos = begin + got
        return bytes(buf)

    def _reopen(self, start: int) -> None:
        self.close()
        self._resp = self._zoom.open_download(self._url, start=start)
        self._pos = start

    def close(self) -> None:
        if self._resp is not None:
            try:
                self._resp.close()
            finally:
                self._resp = None

def _is_retryable_http_error(exc: HttpError) -> bool:
    status = exc.resp.status
    if status in (408, 429) or status >= 500:
        return True
    if status == 403:
        content = exc.content or b""
        return b"rateLimitExceeded" in content or b"userRateLimitExceeded" in content
    return False

def _initiate_resumable_upload(
    creds,
    folder_id: str,
    name: str,
    size: int,
    description: str,
    token_path: Path,
    app_properties: Optional[dict[str, str]] = None,
) -> str:
    """
    Start a Google Drive resumable upload session and return the upload URI.
    Uses the requests library directly for reliable HTTP 308 handling.
    """
    # Proactively refresh if we already know it's expired
    if not creds.valid and creds.refresh_token:
        creds.refresh(GoogleAuthRequest())
        token_path.write_text(creds.to_json(), encoding="utf-8")

    token = creds.token
    if not token:
        creds.refresh(GoogleAuthRequest())
        token_path.write_text(creds.to_json(), encoding="utf-8")
        token = creds.token

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Type": "video/mp4",
        "X-Upload-Content-Length": str(size),
    }
    metadata: dict = {
        "name": name,
        "parents": [folder_id],
        "description": description,
        "copyRequiresWriterPermission": True,
    }
    if app_properties:
        metadata["appProperties"] = dict(app_properties)

    def do_post():
        return requests.post(
            "https://www.googleapis.com/upload/drive/v3/files"
            f"?uploadType=resumable&supportsAllDrives=true&fields={DRIVE_FILE_METADATA_FIELDS}",
            headers=headers,
            json=metadata,
            timeout=30,
        )

    resp = do_post()
    
    # If Drive rejects the token despite our checks, force a refresh and retry
    if resp.status_code == 401 and creds.refresh_token:
        log.warning("Drive returned HTTP 401. Forcing a token refresh and retrying...")
        creds.refresh(GoogleAuthRequest())
        token_path.write_text(creds.to_json(), encoding="utf-8")
        headers["Authorization"] = f"Bearer {creds.token}"
        resp = do_post()

    if resp.status_code != 200:
        raise RuntimeError(f"Failed to initiate Drive resumable upload: HTTP {resp.status_code} {resp.text[:300]}")
    location = resp.headers.get("Location")
    if not location:
        raise RuntimeError("Drive did not return a resumable upload URI.")
    return location


def _query_resume_offset(upload_uri: str, total_size: int, access_token: str) -> int:
    """Ask Drive how many bytes it has acknowledged after an ambiguous chunk response."""
    resp = requests.put(
        upload_uri,
        headers={"Authorization": f"Bearer {access_token}", "Content-Range": f"bytes */{total_size}", "Content-Length": "0"},
        timeout=30,
    )
    if resp.status_code == 308:
        range_hdr = resp.headers.get("Range", "")
        if range_hdr:
            match = re.search(r"-\s*(\d+)$", range_hdr.strip())
            if not match:
                raise RuntimeError(f"Drive returned malformed Range header: {range_hdr!r}")
            return int(match.group(1)) + 1
        return 0
    if resp.status_code in (200, 201):
        return -1  # already complete
    raise RuntimeError(f"Unexpected status querying resume offset: {resp.status_code}")


def _recover_completed_upload(
    drive,
    folder_id: str,
    name: str,
    response_data: Optional[dict] = None,
    expected_size: Optional[int] = None,
    expected_operation_id: Optional[str] = None,
) -> dict:
    """Retrieve and validate completed file metadata; confirm ownership appProperties before marking created."""
    metadata = None
    file_id = response_data.get("id") if isinstance(response_data, dict) else None
    if file_id:
        metadata = drive.files().get(
            fileId=file_id, fields=DRIVE_FILE_METADATA_FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=3)
    else:
        found = find_file(drive, folder_id, name)
        if found and found.get("id"):
            metadata = drive.files().get(
                fileId=found["id"], fields=DRIVE_FILE_METADATA_FIELDS,
                supportsAllDrives=True,
            ).execute(num_retries=3)
    if not metadata or not metadata.get("id"):
        raise RuntimeError(
            f"Drive upload session completed, but file metadata for {name!r} could not be recovered; completion remains unknown."
        )
    if metadata.get("trashed"):
        raise RuntimeError(f"Drive reports completed file {metadata['id']} is trashed.")
    if metadata.get("name") and metadata["name"] != name:
        raise RuntimeError(f"Drive returned unexpected completed file name {metadata['name']!r}.")
    parents = metadata.get("parents") or []
    if folder_id not in parents:
        raise RuntimeError(f"Completed file {metadata['id']} is not verified in the requested destination folder.")
    if expected_size is not None and metadata.get("size") is not None and int(metadata["size"]) != int(expected_size):
        raise RuntimeError(
            f"Completed file size mismatch for {metadata['id']}: expected {expected_size}, got {metadata['size']}."
        )

    ownership_confirmed = False
    if expected_operation_id:
        app_props = metadata.get("appProperties")
        if isinstance(app_props, dict):
            ownership_confirmed = (
                app_props.get(OWNERSHIP_MARKER_KEY) == OWNERSHIP_MARKER_VALUE
                and app_props.get(OPERATION_ID_KEY) == expected_operation_id
                and app_props.get(DESTINATION_FOLDER_KEY) == folder_id
            )
    if not ownership_confirmed:
        log.warning(
            "Drive file %s (%s) completed without matching appProperties ownership metadata; "
            "refusing to grant newly-created ownership authority.",
            metadata.get("id"),
            name,
        )

    return {
        **metadata,
        "existing": not ownership_confirmed,
        "created": ownership_confirmed,
        "ownership_verified": ownership_confirmed,
        "operation_id": expected_operation_id if ownership_confirmed else None,
    }

def upload_recording(
    drive,
    zoom: ZoomClient,
    rec: Recording,
    folder: dict,
    session_num: int,
    bot: Optional["TelegramBot"] = None,
    shutdown_requested=False,
) -> Optional[dict]:
    """
    Stream a Zoom recording directly into Google Drive using a pure-requests
    resumable upload. This uses requests for reliable HTTP 308 handling,
    which eliminates issues with HTTP 308 "Resume Incomplete" responses.

    If bot is provided, a single Telegram message is sent at the start and then
    edited in-place to show live upload progress.
    """
    course_code = folder.get("code", "Course")
    folder_id = folder["id"]
    name = build_drive_filename(rec, course_code, session_num)

    existing = find_file(drive, folder_id, name)
    if existing:
        metadata = drive.files().get(
            fileId=existing["id"],
            fields=DRIVE_FILE_METADATA_FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=3)
        if not metadata.get("id") or metadata.get("trashed"):
            raise RuntimeError(f"Existing Drive file {existing['id']} is missing or trashed.")
        if metadata.get("name") != name:
            raise RuntimeError(f"Drive returned an unexpected filename for existing ID {existing['id']}.")
        if folder_id not in (metadata.get("parents") or []):
            raise RuntimeError(f"Existing Drive file {existing['id']} is not verified in destination {folder_id}.")
        if rec.file_size and metadata.get("size") and int(metadata["size"]) != int(rec.file_size):
            raise RuntimeError(
                f"Existing file {name!r} has a different size from the Zoom recording; refusing to reuse it."
            )
        print(f"  = Already in Drive folder as {name!r}; not uploading again.")
        return {
            **metadata,
            "existing": True,
            "created": False,
            "ownership_verified": False,
            "ownership_proof": None,
        }
    size = rec.file_size or zoom.get_content_length(rec.download_url)
    if size <= 0:
        raise ZoomError("Recording reports 0 bytes.")

    description = f"Zoom meeting {rec.meeting_id} | host {rec.host_email}"
    operation_id = uuid.uuid4().hex
    app_properties = build_drive_app_properties(operation_id, folder_id)

    # We need the raw OAuth credentials object to generate bearer tokens.
    creds = _load_google_credentials(folder)
    token_path = folder["token_file"] if folder and "token_file" in folder else config.GOOGLE_OAUTH_TOKEN_FILE

    # ── Initiate resumable upload session ──────────────────────────────────
    upload_uri = _initiate_resumable_upload(
        creds, folder_id, name, size, description, token_path, app_properties=app_properties
    )
    log.debug("Resumable upload URI obtained for %s", name)

    chunk_size = config.UPLOAD_CHUNK_SIZE
    offset = 0
    failures = 0
    started = time.time()

    # ── Telegram live progress tracking ────────────────────────────────────
    # One message is sent, then edited in-place. Updates fire when:
    #   • a new 10% boundary is crossed, OR
    #   • at least the calculated bytes interval has been sent since the last update
    # Calculate progress interval based on file size
    # Minimum 5MB, or 5% of file size, whichever is larger
    _PROGRESS_INTERVAL_BYTES = max(size // 20, 5 * 1024 * 1024)  # 5% or 5MB minimum
    _PROGRESS_INTERVAL_PCT   = 10                 # 10 %
    progress_msg_id: Optional[int] = None
    last_reported_pct: int = -1
    last_reported_bytes: int = 0

    def _send_progress(current_offset: int, final: bool = False, speed_bps: int = 0) -> None:
        """Send or edit the Telegram progress message."""
        nonlocal progress_msg_id
        if not bot:
            return
        pct = int(current_offset / size * 100) if size else 0
        bar_filled = pct // 5          # 0-20 blocks
        bar = "█" * bar_filled + "░" * (20 - bar_filled)
        if final:
            elapsed = max(time.time() - started, 0.001)
            spd = human_size(int(size / elapsed))
            text = (
                f"✅ <b>Upload complete!</b>\n"
                f"<code>{name}</code>\n\n"
                f"[{bar}] 100%\n"
                f"{human_size(size)} in {elapsed:.0f}s — {spd}/s"
            )
        else:
            text = (
                f"📤 <b>Uploading…</b>\n"
                f"<code>{name}</code>\n\n"
                f"[{bar}] {pct}%\n"
                f"{human_size(current_offset)} / {human_size(size)}"
            )
        if progress_msg_id:
            bot.edit_message(progress_msg_id, text)
        else:
            progress_msg_id = bot.send_message(text)

    def _maybe_update_progress(current_offset: int) -> None:
        """Fire a progress update only if enough has changed."""
        nonlocal last_reported_pct, last_reported_bytes
        if not bot:
            return
        pct_now = int(current_offset / size * 100) if size else 0
        pct_boundary = (pct_now // _PROGRESS_INTERVAL_PCT) * _PROGRESS_INTERVAL_PCT
        bytes_since = current_offset - last_reported_bytes
        if pct_boundary > last_reported_pct or bytes_since >= _PROGRESS_INTERVAL_BYTES:
            last_reported_pct = pct_boundary
            last_reported_bytes = current_offset
            _send_progress(current_offset)
    zoom_resp: Optional[requests.Response] = None

    def _zoom_stream_at(start: int) -> requests.Response:
        nonlocal zoom_resp
        if zoom_resp is not None:
            try:
                zoom_resp.close()
            except Exception:
                pass
            zoom_resp = None
        zoom_resp = zoom.open_download(rec.download_url, start=start)
        return zoom_resp

    def _shutdown_now() -> bool:
        return bool(shutdown_requested() if callable(shutdown_requested) else shutdown_requested)

    def _reconcile_after_ambiguous_response(reopen_zoom: bool = True) -> Optional[dict]:
        nonlocal offset, failures
        while True:
            try:
                if creds.expired or not creds.token:
                    creds.refresh(GoogleAuthRequest())
                    token_path.parent.mkdir(parents=True, exist_ok=True)
                    token_path.write_text(creds.to_json(), encoding="utf-8")
                confirmed = _query_resume_offset(upload_uri, size, creds.token)
                if confirmed == -1:
                    return _recover_completed_upload(
                        drive,
                        folder_id,
                        name,
                        expected_size=size,
                        expected_operation_id=operation_id,
                    )
                if confirmed < 0 or confirmed > size:
                    raise RuntimeError(f"Drive returned invalid resumable offset {confirmed}.")
                offset = confirmed
                # During a live retry, reposition Zoom to Drive's acknowledged offset.
                # The terminal completion probe runs after the Zoom stream has closed
                # and must not reopen a new download at EOF.
                if reopen_zoom:
                    _zoom_stream_at(offset)
                return None
            except Exception as exc:
                if "401" in str(exc) and creds.refresh_token:
                    try:
                        creds.refresh(GoogleAuthRequest())
                        token_path.parent.mkdir(parents=True, exist_ok=True)
                        token_path.write_text(creds.to_json(), encoding="utf-8")
                        continue
                    except Exception as refresh_exc:
                        exc = refresh_exc
                failures += 1
                if failures > config.MAX_RETRIES:
                    raise RuntimeError(
                        f"Could not reconcile Drive upload state after {config.MAX_RETRIES} retries; stopping safely."
                    ) from exc
                backoff_sleep(failures)

    def _attach_ownership_proof(result_data: dict) -> dict:
        if result_data.get("created") is True and result_data.get("ownership_verified") is True:
            created_at = result_data.get("createdTime")
            if not isinstance(created_at, str) or not created_at.strip():
                created_at = datetime.now(timezone.utc).isoformat()
            result_data["ownership_proof"] = create_ownership_proof(
                file_id=str(result_data["id"]),
                operation_id=operation_id,
                destination_folder_id=folder_id,
                created_at=created_at,
            )
        else:
            result_data["ownership_proof"] = None
        return result_data

    try:
        _zoom_stream_at(0)
        _send_progress(0)   # send the initial "0%" progress message

        while offset < size:
            # Check for shutdown signal
            if _shutdown_now():
                log.info("Upload interrupted by shutdown signal at offset %d/%d", offset, size)
                return None
            # Refresh token if it has expired
            if creds.expired or not creds.token:
                creds.refresh(GoogleAuthRequest())
                token_path.parent.mkdir(parents=True, exist_ok=True)
                token_path.write_text(creds.to_json(), encoding="utf-8")

            chunk_end = min(offset + chunk_size, size) - 1  # inclusive
            actual_chunk = chunk_end - offset + 1

            # Read the chunk from the Zoom stream
            buf = bytearray(actual_chunk)
            view = memoryview(buf)
            got = 0
            try:
                while got < actual_chunk:
                    n = zoom_resp.raw.readinto(view[got:])
                    if not n:
                        break
                    got += n
            except (urllib3.exceptions.HTTPError, requests.RequestException, OSError) as exc:
                log.warning("Zoom download interrupted at offset %d: %s", offset, exc)
                failures += 1
                if failures > config.MAX_RETRIES:
                    raise ConnectionError(f"Zoom download failed after {failures} attempts: {exc}") from exc
                backoff_sleep(failures)
                _zoom_stream_at(offset)
                continue

            if got < actual_chunk:
                # Stream ended early; try to recover
                failures += 1
                if failures > config.MAX_RETRIES:
                    raise ConnectionError("Zoom stream ended early repeatedly; giving up.")
                log.warning("Zoom stream ended early (%d/%d bytes); retrying from offset %d", got, actual_chunk, offset)
                backoff_sleep(failures)
                _zoom_stream_at(offset)
                continue

            chunk_bytes = bytes(buf)

            # ── PUT the chunk to Drive ────────────────────────────────────
            headers = {
                "Authorization": f"Bearer {creds.token}",
                "Content-Length": str(actual_chunk),
                "Content-Range": f"bytes {offset}-{chunk_end}/{size}",
            }
            try:
                put_resp = requests.put(upload_uri, headers=headers, data=chunk_bytes,
                                        timeout=(10, config.HTTP_TIMEOUT_SECONDS))
            except requests.RequestException as exc:
                log.warning("Drive PUT network error: %s", exc)
                failures += 1
                if failures > config.MAX_RETRIES:
                    raise RuntimeError("Drive upload retry limit exhausted after a network error.") from exc
                backoff_sleep(failures)
                completed = _reconcile_after_ambiguous_response()
                if completed:
                    _send_progress(size, final=True)
                    return _attach_ownership_proof(completed)
                continue
            status_code = put_resp.status_code

            if status_code in (200, 201):
                failures = 0
                try:
                    response_data = put_resp.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    raise RuntimeError("Drive reported completion with invalid response metadata.") from exc
                data = _recover_completed_upload(
                    drive,
                    folder_id,
                    name,
                    response_data=response_data,
                    expected_size=size,
                    expected_operation_id=operation_id,
                )
                print(f"\r  Uploading: 100.0%  ({human_size(size)} / {human_size(size)})", flush=True)
                elapsed = max(time.time() - started, 0.001)
                print(f"\n  + Uploaded {human_size(size)} in {elapsed:.0f}s ({human_size(int(size / elapsed))}/s)")
                _send_progress(size, final=True)
                return _attach_ownership_proof(data)

            elif status_code == 308:
                # Resume Incomplete — the server's Range header is authoritative.
                failures = 0
                range_hdr = put_resp.headers.get("Range", "")
                if range_hdr:
                    match = re.search(r"-\s*(\d+)$", range_hdr.strip())
                    if not match:
                        raise RuntimeError(f"Drive returned malformed Range header: {range_hdr!r}")
                    new_offset = int(match.group(1)) + 1
                else:
                    new_offset = 0
                if new_offset < 0 or new_offset > size:
                    raise RuntimeError(f"Drive returned invalid acknowledged offset {new_offset}.")
                previous_offset = offset
                offset = new_offset
                if offset != previous_offset + actual_chunk:
                    _zoom_stream_at(offset)
                pct = offset / size * 100
                print(f"\r  Uploading: {pct:5.1f}%  ({human_size(offset)} / {human_size(size)})", end="", flush=True)
                _maybe_update_progress(offset)

            elif status_code == 401:
                failures += 1
                if not creds.refresh_token or failures > config.MAX_RETRIES:
                    raise RuntimeError("Drive rejected the upload token and it could not be refreshed safely.")
                log.warning("Drive rejected the upload token; refreshing and reconciling the resumable offset.")
                creds.refresh(GoogleAuthRequest())
                token_path.parent.mkdir(parents=True, exist_ok=True)
                token_path.write_text(creds.to_json(), encoding="utf-8")
                completed = _reconcile_after_ambiguous_response()
                if completed:
                    _send_progress(size, final=True)
                    return _attach_ownership_proof(completed)

            elif status_code in (408, 429, 500, 502, 503, 504):
                failures += 1
                if failures > config.MAX_RETRIES:
                    raise RuntimeError(
                        f"Drive returned HTTP {status_code}; upload retry limit ({config.MAX_RETRIES}) exhausted."
                    )
                retry_after = 0.0
                if status_code == 429:
                    try:
                        retry_after = max(0.0, float(put_resp.headers.get("Retry-After", 0)))
                    except (TypeError, ValueError):
                        retry_after = 0.0
                log.warning("Drive returned ambiguous HTTP %d; reconciling server offset (attempt %d).",
                            status_code, failures)
                backoff_sleep(failures, retry_after)
                completed = _reconcile_after_ambiguous_response()
                if completed:
                    _send_progress(size, final=True)
                    return _attach_ownership_proof(completed)
            else:
                raise RuntimeError(
                    f"Drive upload failed with unexpected HTTP {status_code}: {put_resp.text[:300]}"
                )

    finally:
        if zoom_resp is not None:
            try:
                zoom_resp.close()
            except Exception:
                pass

    # A 308 at the advertised file size is still not proof of completion.
    # Reconcile through the same authenticated path used for ambiguous responses:
    # it supplies size/token, refreshes a rejected token, and only returns a file
    # after Drive reports that the session is complete.
    result = _reconcile_after_ambiguous_response(reopen_zoom=False)
    if result is None:
        raise RuntimeError(
            f"Drive upload reached local EOF but the resumable session is not complete "
            f"(server offset {offset}/{size})."
        )
    elapsed = max(time.time() - started, 0.001)
    print(f"\n  + Uploaded {human_size(size)} in {elapsed:.0f}s ({human_size(int(size / elapsed))}/s)")
    _send_progress(size, final=True)
    return _attach_ownership_proof(result)

