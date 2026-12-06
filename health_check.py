#!/usr/bin/env python3
"""
health_check.py - Lightweight HTTP health check server for Railway deployment monitoring.
Run on a separate port (default 8080) to avoid conflicts with the bot.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify

import config

log = logging.getLogger("zoom_to_drive.health")

app = Flask(__name__)

# Get port from environment (Render injects PORT, Railway uses HEALTH_PORT/PORT) or use default
HEALTH_PORT = int(os.getenv("PORT", os.getenv("HEALTH_PORT", "8080")))

# Simple cache for API connectivity checks (30 seconds)
_last_health_check_time = 0
_cached_health_checks = {}


def check_zoom_credentials() -> tuple[bool, str]:
    """Check if Zoom credentials are configured."""
    if (
        not config.ZOOM_ACCOUNT_ID
        or not config.ZOOM_CLIENT_ID
        or not config.ZOOM_CLIENT_SECRET
        or not config.ZOOM_USER_ID
    ):
        return False, "Zoom credentials missing"
    return True, "OK"


def check_telegram_credentials() -> tuple[bool, str]:
    """Check if Telegram credentials and authorization settings are configured."""
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        return False, "Telegram credentials missing"
    if config.parse_telegram_chat_id(config.TELEGRAM_CHAT_ID) is None:
        return False, "Invalid TELEGRAM_CHAT_ID"
    auth_valid, _, auth_err = config.validate_telegram_authorized_user_ids(
        config.TELEGRAM_AUTHORIZED_USER_IDS
    )
    if not auth_valid:
        return False, auth_err or "Telegram authorized user IDs missing or invalid"
    return True, "OK"


def check_google_credentials() -> tuple[bool, str]:
    """Check if Google Drive credentials are configured."""
    if config.GOOGLE_AUTH_MODE == "oauth":
        has_folder_tokens = any(
            f.get("token_file") and Path(f["token_file"]).exists()
            for f in config.FOLDERS.values()
        )
        if (
            not config.GOOGLE_OAUTH_CLIENT_FILE.exists()
            and not config.GOOGLE_OAUTH_TOKEN_FILE.exists()
            and not has_folder_tokens
        ):
            return False, f"OAuth files not found: {config.GOOGLE_OAUTH_CLIENT_FILE}"
    elif config.GOOGLE_AUTH_MODE == "service_account":
        if not config.GOOGLE_SERVICE_ACCOUNT_FILE.exists():
            return False, f"Service account file not found: {config.GOOGLE_SERVICE_ACCOUNT_FILE}"
    else:
        return False, f"Invalid GOOGLE_AUTH_MODE: {config.GOOGLE_AUTH_MODE}"
    return True, "OK"


def check_undo_ownership_secret() -> tuple[bool, str]:
    """Check UNDO_OWNERSHIP_HMAC_SECRET format and weak-pattern validation rules."""
    ok, _, reason = config.validate_undo_ownership_hmac_secret(config.UNDO_OWNERSHIP_HMAC_SECRET)
    if not ok:
        return False, reason
    return True, "OK"


def check_routing_config() -> tuple[bool, str]:
    """Verify Grade/Part Drive folder and index (native Google Docs or binary DOCX) routing."""
    problems = config.validate_part_routing_config()
    if problems:
        return False, "; ".join(problems)
    return True, "OK"


def check_index_support() -> tuple[bool, str]:
    """Verify offline capability to handle both binary DOCX and native Google Docs indexes."""
    try:
        import docx_updater  # noqa: F401
        import gdocs_updater  # noqa: F401
        from drive_api import get_docs_service  # noqa: F401
    except Exception as exc:
        return False, f"Index writer backend unavailable: {exc}"
    if set(config.SUPPORTED_INDEX_MIMES) != {config.DOCX_INDEX_MIME, config.GOOGLE_DOC_INDEX_MIME}:
        return False, "Supported index MIME configuration is incomplete."
    return True, "Supported: binary DOCX and native Google Docs indexes"


def check_webhook_config() -> tuple[bool, str]:
    """Verify webhook settings when webhook mode is enabled."""
    if config.TELEGRAM_USE_WEBHOOK and not config.TELEGRAM_WEBHOOK_URL:
        return False, "TELEGRAM_USE_WEBHOOK is true but TELEGRAM_WEBHOOK_URL is empty"
    return True, "OK"


def evaluate_readiness() -> tuple[bool, dict[str, tuple[bool, str]]]:
    """Evaluate local readiness checks without unnecessary live external API calls."""
    checks = {
        "zoom": check_zoom_credentials(),
        "telegram": check_telegram_credentials(),
        "google": check_google_credentials(),
        "routing": check_routing_config(),
        "index_support": check_index_support(),
        "webhook": check_webhook_config(),
        "undo_ownership": check_undo_ownership_secret(),
        "state": check_state_files(),
    }
    return all(status for status, _ in checks.values()), checks


def _format_check_results(checks: dict[str, tuple[bool, str]]) -> dict[str, dict[str, object]]:
    return {name: {"status": ok, "message": msg} for name, (ok, msg) in checks.items()}


def check_state_files() -> tuple[bool, str]:
    """Check if state files are accessible, writable, and no unrecovered restore journal remains."""
    try:
        from backup_restore import _journal_path_for

        storage_ok, storage_msg = config.verify_persistent_storage(config.STATE_FILE.parent)
        if not storage_ok:
            return False, storage_msg

        journal_path = _journal_path_for(config.STATE_FILE)
        if journal_path.exists():
            return False, "Incomplete restore transaction journal present; recovery required"
        if config.STATE_FILE.exists():
            data = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False, "State file is not a JSON object"
        if config.UNDO_FILE.exists():
            undo_data = json.loads(config.UNDO_FILE.read_text(encoding="utf-8"))
            if not isinstance(undo_data, list):
                return False, "Undo file is not a JSON array"
        return True, "OK"
    except Exception as e:
        return False, f"State file error: {e}"


def check_zoom_api() -> tuple[bool, str]:
    """Verify Zoom API connectivity by attempting to get a token."""
    try:
        from zoom_api import ZoomClient
        client = ZoomClient()
        client._get_token()  # Lightweight token fetch
        return True, "OK"
    except Exception as e:
        return False, str(e)


def _grade_folder_for(grade: str) -> dict | None:
    target = str(grade).upper().strip()
    return next(
        (folder for folder in config.FOLDERS.values() if str(folder.get("code", "")).upper() == target),
        None,
    )


def _check_configured_indexes(drive) -> tuple[bool, str]:
    """Verify configured Part index metadata and Google Docs accessibility when PART_ROUTING is set."""
    from drive_api import get_docs_service

    docs_clients: dict[str, object] = {}
    checked = 0
    gdoc_count = 0
    docx_count = 0
    for grade, parts in (config.PART_ROUTING or {}).items():
        if not isinstance(parts, dict):
            continue
        grade_folder = _grade_folder_for(grade)
        for part_num, dest in parts.items():
            if not isinstance(dest, dict):
                continue
            folder_id = str(dest.get("folder_id", "")).strip()
            index_id = str(dest.get("index_file_id", "")).strip()
            if not folder_id or not index_id or folder_id.startswith("YOUR_") or index_id.startswith("YOUR_"):
                continue
            meta = getattr(drive, "files")().get(
                fileId=index_id,
                fields="id,name,mimeType,parents,trashed",
                supportsAllDrives=True,
            ).execute()
            if not isinstance(meta, dict) or meta.get("id") != index_id:
                return False, f"{grade} Part {part_num} index metadata mismatch."
            if meta.get("trashed"):
                return False, f"{grade} Part {part_num} index {index_id} is in the Drive Bin."
            if folder_id not in (meta.get("parents") or []):
                return False, f"{grade} Part {part_num} index {index_id} is not inside folder {folder_id}."
            mime = meta.get("mimeType")
            if mime == config.GOOGLE_DOC_INDEX_MIME:
                gdoc_count += 1
                docs_key = str(grade).upper()
                if docs_key not in docs_clients:
                    docs_clients[docs_key] = get_docs_service(grade_folder)
                doc = getattr(docs_clients[docs_key], "documents")().get(documentId=index_id).execute()
                if not isinstance(doc, dict) or not doc.get("revisionId"):
                    return False, f"{grade} Part {part_num} Google Doc {index_id} is missing revisionId."
            elif mime == config.DOCX_INDEX_MIME:
                docx_count += 1
            else:
                return False, f"{grade} Part {part_num} index has unsupported mimeType {mime!r}."
            checked += 1
    if checked == 0:
        return True, "OK"
    return True, f"OK ({checked} indexes verified: {gdoc_count} google_doc, {docx_count} binary_docx)"


def check_google_api() -> tuple[bool, str]:
    """Verify Google Drive (and configured Google Docs/DOCX index) API connectivity."""
    try:
        from drive_api import get_drive_service
        drive = get_drive_service()
        # Simple list call with minimal fields
        getattr(drive, "files")().list(
            pageSize=1, fields="files(id)", supportsAllDrives=True
        ).execute()
        if any(isinstance(parts, dict) and parts for parts in (config.PART_ROUTING or {}).values()):
            return _check_configured_indexes(drive)
        return True, "OK"
    except Exception as e:
        return False, str(e)


def check_telegram_api() -> tuple[bool, str]:
    """Verify Telegram API connectivity with getMe call."""
    try:
        import requests
        resp = requests.get(f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/getMe",
                           timeout=10)
        return resp.status_code == 200, "OK" if resp.status_code == 200 else f"HTTP {resp.status_code}"
    except Exception as e:
        return False, str(e)


@app.route("/livez")
def livez():
    """Lightweight process liveness probe (no external API calls or mount checks)."""
    return jsonify({
        "status": "alive",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }), 200


@app.route("/readyz")
def readyz():
    """Local readiness probe validating config, secrets, routing, and persistent storage."""
    ready, checks = evaluate_readiness()
    payload = {
        "status": "ready" if ready else "not_ready",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": _format_check_results(checks),
    }
    return jsonify(payload), (200 if ready else 503)


@app.route("/health")
def health_check():
    """Health check endpoint for deployment monitoring."""
    global _last_health_check_time, _cached_health_checks

    # Use cached results if less than 30 seconds old
    now = time.time()
    if now - _last_health_check_time < 30 and _cached_health_checks:
        checks = _cached_health_checks
    else:
        _, local_checks = evaluate_readiness()
        checks = {
            **local_checks,
            "zoom_api": check_zoom_api(),
            "google_api": check_google_api(),
            "telegram_api": check_telegram_api(),
        }
        _cached_health_checks = checks
        _last_health_check_time = now

    all_ok = all(status for status, _ in checks.values())

    response = {
        "status": "ok" if all_ok else "degraded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": _format_check_results(checks),
    }

    status_code = 200 if all_ok else 503
    return jsonify(response), status_code


@app.route("/")
def index():
    """Root endpoint with basic info."""
    return jsonify({
        "service": "zoom-drive health check",
        "version": "1.0",
        "livez_endpoint": "/livez",
        "readyz_endpoint": "/readyz",
        "health_endpoint": "/health",
        "supported_index_types": list(config.SUPPORTED_INDEX_TYPE_LABELS.values()),
    })


def main():
    """Run the health check server."""
    # Setup basic logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    
    log.info("Starting health check server on port %d", HEALTH_PORT)
    health_host = os.getenv("HEALTH_HOST", config.WEBHOOK_HOST)
    app.run(host=health_host, port=HEALTH_PORT, threaded=True)


if __name__ == "__main__":
    main()
