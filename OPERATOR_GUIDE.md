# Zoom-to-Drive Operator & Deployment Guide

This guide explains how to configure, test, deploy, monitor, back up, restore, and safely troubleshoot **zoom-drive** without assuming prior Python or DevOps expertise.

---

## 1. What the Application Does

`zoom-drive` automates moving Zoom cloud recordings into Google Drive and recording video links into configured index files (native Google Docs or binary `.docx`) via an interactive Telegram bot:

1. Fetches recent Zoom cloud recordings (`zoom_api.py`).
2. Shows pending recordings to an authorized human in Telegram (`telegram_bot.py`).
3. Streams approved recordings directly from Zoom to a Grade/Part Google Drive folder using resumable uploads (`drive_api.py`, `upload_lifecycle.py`) without writing temporary video files to disk.
4. Inserts and read-back verifies the hyperlink inside the configured index file (`docx_updater.py`, which dispatches native Google Docs to `gdocs_updater.py`).
5. Stores recording status (`processed.json`), Undo history (`undo_history.json`), and cryptographic ownership/completion proofs so `/undo`, `/backup`, and `/restore` operate safely.

---

## 2. Supported Runtime & Python Version

- **Production container & primary CI runtime:** **Python 3.11** (`python:3.11-slim` in `Dockerfile`).
- **Secondary compatibility check:** Python 3.13 syntax compilation & tests in CI.
- **Process model (CRITICAL):** **Single-process, single-instance only.**
  - Run **one** `python bot_runtime.py --bot` process per `DATA_DIR`.
  - An OS-level lock (`.bot_runtime.lock`) prevents a second local process from sharing the same state directory, and horizontal multi-replica scaling (`replicas > 1` or `gunicorn -w 2+`) is **not supported** against local JSON files.

---

## 3. Required & Key Environment Variables

Start from `env.example` (never commit `.env` or real secrets to Git):

| Variable | Required? | Purpose |
| --- | --- | --- |
| `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`, `ZOOM_USER_ID` | Yes | Zoom Server-to-Server OAuth credentials & user email/ID (never use `"me"`). |
| `TELEGRAM_BOT_TOKEN` | Yes | Token from `@BotFather`. |
| `TELEGRAM_CHAT_ID` | Yes | Numeric private or group chat ID where the bot posts (`-100...` for supergroups). |
| `TELEGRAM_AUTHORIZED_USER_IDS` | Yes | Comma-separated **positive numeric Telegram user IDs** allowed to control the bot (never put a group chat ID here). |
| `PART_ROUTING_JSON` | Yes | JSON map of manually verified Drive `folder_id` and supported `index_file_id` (native Google Docs or binary `.docx`) per Grade (`G9`, `G10`) and Part (`"1"`, `"2"`, ...). |
| `UNDO_OWNERSHIP_HMAC_SECRET` | Yes | 64+ hex characters (minimum 256 bits) generated with `secrets.token_hex(32)` to HMAC-sign proofs, receipts, and backups. |
| `GOOGLE_AUTH_MODE` | Yes | `oauth` (default, per-Grade token JSON) or `service_account`. |
| `GOOGLE_TOKEN_G9_JSON` / `GOOGLE_TOKEN_G10_JSON` or `GOOGLE_SERVICE_ACCOUNT_JSON` | Yes | Single-line JSON credentials injected via secret env vars in cloud deployments. |
| `DATA_DIR` | Yes (Cloud) | State directory (`/app/data` on Render/Docker). |
| `REQUIRE_PERSISTENT_STORAGE` | Yes (Cloud) | `true` in production containers so startup & `/readyz` refuse unmounted ephemeral storage. |
| `UNDO_DELETE_PERMANENTLY` / `UNDO_PERMANENT_DELETE_CONFIRM` | Optional | Leave `0` (safe Move-to-Bin default). Permanent deletion requires `1` AND `I_UNDERSTAND_PERMANENT_DELETE`. |

---

## 4. Generating `UNDO_OWNERSHIP_HMAC_SECRET`

Run this in **Windows PowerShell** (using your project `.venv`) to generate a 256-bit cryptographically random secret:

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

Important rules:
- Paste the generated 64-character hex string into your hosting secret manager (`UNDO_OWNERSHIP_HMAC_SECRET`) or local `.env` only.
- Weak/short/placeholder secrets (e.g., `replace_with_64_hex_char_random_secret`, sequential hex bytes, repeated patterns) are rejected at startup and by `/readyz`.
- Never store this secret inside index files, `processed.json`, `undo_history.json`, backup ZIPs, logs, or Git.

---

## 5. Configuring Telegram Authorized User IDs

1. Keep `TELEGRAM_CHAT_ID` (which chat the bot lives in) **separate** from `TELEGRAM_AUTHORIZED_USER_IDS` (which human user accounts may send `/run`, `/undo`, `/backup`, `/restore`, `/reset`, or tap inline buttons).
2. To find your numeric Telegram user ID, send a message to a trusted ID lookup bot such as `@userinfobot` or inspect an authorized test update payload—a personal user ID is always a **positive integer** (e.g., `123456789`).
3. Channel posts (`sender_chat`), bot accounts (`is_bot=true`), and unlisted senders are fail-closed rejected across messages, edited messages, documents, callbacks, and webhook requests.

---

## 6. Configuring Grade & Part Routing (`PART_ROUTING_JSON`)

`FOLDERS` in `config.py` defines only Grade account/token profiles (`G9`, `G10`) and topic keywords—never Drive destination IDs.

- **Cumulative session rule:**
  - `part_number = floor((session_number - 1) / sessions_per_part) + 1`
  - **G9:** 4 sessions per Part (S1–4 -> Part 1, S5–8 -> Part 2, etc.).
  - **G10:** 10 sessions per Part (S1–10 -> Part 1, S11–20 -> Part 2, etc.).
- **Strict rules:**
  - Part keys must start at `"1"` and remain contiguous (`"1"`, `"2"`, `"3"`, ...).
  - Every Part must specify a manually verified `folder_id` and `index_file_id` (no duplicate folder IDs or duplicate index IDs across Parts).
  - **Supported index types:** native Google Docs (`application/vnd.google-apps.document`) and binary `.docx` files are supported. Each index must reside directly inside its Part's `folder_id` and be shared with the Google account used for that Grade.

Example format (replace every `VERIFIED_...` ID with your real Google Drive IDs):

```json
{"G9":{"1":{"folder_id":"VERIFIED_G9_P1_FOLDER_ID","index_file_id":"VERIFIED_G9_P1_INDEX_ID"}},"G10":{"1":{"folder_id":"VERIFIED_G10_P1_FOLDER_ID","index_file_id":"VERIFIED_G10_P1_INDEX_ID"}}}
```

---

## 7. Configuring Google Credentials

- **OAuth mode (`GOOGLE_AUTH_MODE=oauth`):**
  - Run `.\.venv\Scripts\python.exe auth_all.py` locally once per Grade account to generate `token_*.json` (`credentials.json` is excluded from Git).
  - For Render/Railway/Botkeep, minify each token JSON into a single-line string and set `GOOGLE_TOKEN_G9_JSON` and `GOOGLE_TOKEN_G10_JSON` in secret env vars.
- **Service Account mode (`GOOGLE_AUTH_MODE=service_account`):**
  - Share every destination folder and index file (native Google Docs or binary `.docx`) with the service account email, then paste the single-line JSON into `GOOGLE_SERVICE_ACCOUNT_JSON`.

---

## 8. Backups: Creation & Validation (`/backup`)

1. Send `/backup` in Telegram from an authorized user account.
2. The bot snapshots `processed.json` and `undo_history.json` under its shared state lock, computes SHA-256 digests, signs `backup_manifest.json` with `UNDO_OWNERSHIP_HMAC_SECRET`, and sends a `.zip` file.
3. Keep downloaded backups in a safe location **separate** from your `UNDO_OWNERSHIP_HMAC_SECRET`.

---

## 9. Restore, Startup Recovery & Revalidation (`/restore`)

1. Upload a backup `.zip` created by `/backup` directly to the authorized Telegram chat.
2. Before modifying any live file, `backup_restore.py`:
   - Enforces archive size limits, rejects symlinks/directories/path traversal/unsupported compression/encryption, checks CRC-32, rejects duplicate JSON keys and `NaN`/`Infinity`, validates both schemas & versions, and verifies the HMAC-signed `backup_manifest.json` SHA-256 hashes (legacy unsigned ZIPs are rejected by default).
   - **Forces all restored terminal/hiding processing statuses (e.g., `uploaded`, `verified`, `skipped`, `partial`) into `needs_revalidation`** so stale/restored backups cannot hide recordings from `/run`.
   - Stages and atomically swaps both state files using a rollback journal (`.restore_tx_journal.json`). If a crash happens mid-restore, `bot_runtime.py` automatically rolls back or finalizes cleanup on startup before accepting commands.
3. On the next `/run`, every `needs_revalidation` recording is **independently verified against live Google Drive and the configured index**:
   - Valid video + ownership metadata + matching index link -> promoted back to `verified` without uploading a duplicate video.
   - Missing index link with valid video -> repairs the index without re-uploading the video.
   - Missing/trashed/mismatched Drive video -> marked `failed` and stays visible for operator inspection (never hidden).

---

## 10. Rotating `UNDO_OWNERSHIP_HMAC_SECRET` (Impact on Old Backups & Undo)

- Do **not** auto-rotate `UNDO_OWNERSHIP_HMAC_SECRET` on restarts or deploys.
- Changing `UNDO_OWNERSHIP_HMAC_SECRET` immediately invalidates every signature created with the old secret:
  - Previously created signed backup `.zip` files will be **rejected** by `/restore`.
  - Historical `undo_history.json` ownership proofs, index proofs/receipts, and action receipts will fail HMAC verification, turning those historical Undo entries non-destructive (`Nothing was changed`).
- If rotation is required (e.g., secret leak), first finish any pending `/undo` operations and take a clean backup awareness snapshot, rotate the secret, redeploy, and send `/backup` to create a newly signed backup under the new key.

---

## 11. How Undo Ownership & Index Safety Are Verified

- **Video deletion/trashing (`/undo`):** Requires BOTH a valid HMAC-signed `ownership_proof` (bound to `file_id`, `operation_id`, `destination_folder_id`) AND matching live Drive metadata (`appProperties` marker/operation/destination, live parent folder, not tampered). Reused pre-existing Drive files never receive ownership proofs and are never trashed or deleted. Default action moves the video to Drive Bin; permanent deletion requires dual env flags plus a second Telegram confirmation button.
- **Index revert safety:** Uses two-stage proofs. Binary `.docx` indexes use `docx_undo_proof` (pre-write snapshot preserving `original_cell_xml`) and `docx_completion_receipt` (post-write `post_cell_xml` after upload and read-back verification). Native Google Docs indexes use `gdoc_undo_proof`/`gdoc_completion_receipt` with original/post cell snapshots and revision IDs.
  On Undo, live Drive metadata, configured `PART_ROUTING_JSON`, the index's supported MIME/kind, exact `table`/`row` coordinates or authenticated **Date** row identity, target hyperlink URL, and unmodified post-write snapshot/revision must all agree—otherwise Undo aborts (`CELL_MODIFIED`) without overwriting human edits or trashing the video.

---

## 12. Legacy Unsigned Undo Records

Historical Undo records created before cryptographic signing (or entries whose files pre-existed in Drive) stay **visible** in `/undo` history for auditability, but they remain **strictly non-destructive**: tapping Undo on them reports why no Drive deletion or index write is authorized and leaves both Drive and local state untouched.

---

## 13. How Persistent Storage Works

- `Dockerfile` deliberately omits `VOLUME ["/app/data"]` so an unconfigured container **cannot** mask a missing mount with an anonymous temporary Docker volume.
- With `DATA_DIR=/app/data` and `REQUIRE_PERSISTENT_STORAGE=true`, startup and `/readyz` check:
  1. On Linux containers (`/proc/self/mountinfo` + `os.path.ismount`), `/app/data` sits on an attached persistent filesystem (rejecting container overlay rootfs `/` and ephemeral `tmpfs`).
  2. An atomic write -> flush -> `fsync` -> `os.replace` -> read-back -> cleanup probe succeeds without touching live state files.
  3. No incomplete `.restore_tx_journal.json` exists and both JSON state files are structurally readable.

---

## 14. Running Locally (Windows PowerShell)

1. Activate virtual environment and validate configuration (offline checks, no Zoom/Drive writes):
   ```powershell
   .\.venv\Scripts\Activate.ps1
   copy env.example .env
   # Edit .env carefully with real settings (never commit .env)
   .\.venv\Scripts\python.exe validate_env.py
   .\.venv\Scripts\python.exe validate_config.py
   ```
2. Dry-run pipeline once (reads Zoom metadata only, prompts in Telegram, no uploads):
   ```powershell
   .\.venv\Scripts\python.exe bot_runtime.py --days 7 --dry-run
   ```
3. Run persistent bot mode locally:
   ```powershell
   .\.venv\Scripts\python.exe bot_runtime.py --bot
   ```

---

## 15. Running Offline Tests & Security Checks (Windows PowerShell)

All automated tests run strictly offline with fake APIs and temporary directories:

```powershell
# Full regression & security test suite (Python 3.11)
.\.venv\Scripts\python.exe -m pytest -v

# Bytecode syntax check (Python 3.11 and 3.13 if installed)
.\.venv\Scripts\python.exe -m compileall -q -x '\.venv' .
py -3.13 -m compileall -q -x '\.venv' .

# Static analysis & security gates
.\.venv\Scripts\python.exe -m pylint --errors-only --ignore=app.py *.py
.\.venv\Scripts\python.exe -m bandit -r . -x "./.venv,./tests,./app.py" --severity-level medium --confidence-level medium

# Rebuild Botkeep deployment archive cleanly (`botkeep_deploy.zip`, 23 runtime entries; see BOTKEEP_DEPLOYMENT.md)
.\.venv\Scripts\python.exe prepare_botkeep_deploy.py
```

---

## 16. Building & Testing Docker Locally (Linux / Docker Desktop)

```powershell
# Build image
docker build -t zoom-drive:local .

# 1) Confirm missing-mount refusal when REQUIRE_PERSISTENT_STORAGE=true
docker run --rm -e REQUIRE_PERSISTENT_STORAGE=true -e DATA_DIR=/app/data zoom-drive:local python bot_runtime.py --bot

# 2) Run with explicit host volume mount and dummy test config
mkdir C:\temp\zoom-data-test -Force | Out-Null
docker run -d --name zoom-drive-test -p 18080:8080 `
  -v C:\temp\zoom-data-test:/app/data `
  -e PORT=8080 -e DATA_DIR=/app/data -e REQUIRE_PERSISTENT_STORAGE=true `
  -e ZOOM_ACCOUNT_ID=test -e ZOOM_CLIENT_ID=test -e ZOOM_CLIENT_SECRET=test -e ZOOM_USER_ID=test@example.com `
  -e TELEGRAM_BOT_TOKEN=123:test -e TELEGRAM_CHAT_ID=-100123 -e TELEGRAM_AUTHORIZED_USER_IDS=42 `
  -e UNDO_OWNERSHIP_HMAC_SECRET=$(.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))") `
  -e GOOGLE_AUTH_MODE=service_account -e 'GOOGLE_SERVICE_ACCOUNT_JSON={"type":"service_account","project_id":"test"}' `
  -e 'PART_ROUTING_JSON={"G9":{"1":{"folder_id":"f9","index_file_id":"i9"}},"G10":{"1":{"folder_id":"f10","index_file_id":"i10"}}}' `
  zoom-drive:local
```

---

## 17. Verifying Health & Readiness Endpoints

- **`GET /livez`** (Docker `HEALTHCHECK`): Returns HTTP `200` `{"status": "alive"}` whenever the HTTP server responds. Does not hit Zoom, Drive, or Telegram.
- **`GET /readyz`** (Render `healthCheckPath`): Returns HTTP `200` `{"status": "ready", "checks": {...}}` **only** when Zoom/Telegram/Google config, `PART_ROUTING_JSON`, `UNDO_OWNERSHIP_HMAC_SECRET`, attached persistent storage mount & atomic write probe, and state/journal integrity all pass (no live external Zoom/Drive/Telegram calls). Returns `503` if any check fails.
- **`GET /health`**: Detailed diagnostic view combining `/readyz` local checks plus cached (`30s`) live API checks (`zoom_api`, `google_api`, `telegram_api`).

---

## 18. Deploying to Render

1. Push the verified branch/PR to GitHub and wait for all CI release gates (`Test, Compile, Lint & Package`, `Blocking Security & Dependency Audit`, `Blocking Docker Build, Storage & Readiness Verification`) to pass.
2. In Render Dashboard: **New + -> Blueprint**, select the repository (`render.yaml` sets `runtime: docker`, `plan: starter` for persistent disk support, `disk.mountPath: /app/data`, `DATA_DIR=/app/data`, `REQUIRE_PERSISTENT_STORAGE=true`, `healthCheckPath: /readyz`).
3. Populate every `sync: false` secret variable in Render's UI—never hardcode secrets in `render.yaml`.
4. Ensure **instance count = 1** (single instance only; never autoscale to `> 1` replicas).

---

## 19. Staging Persistent-Disk Survival Test Procedure

Before production launch, run this safe **non-production staging** check on a staging Render service using only dummy/staging credentials (never real student/Zoom/Drive data):

1. Deploy staging from `render.yaml` (`plan: starter`, disk attached at `/app/data`).
2. Confirm `GET https://<staging-url>/readyz` returns HTTP `200` with `"state": {"status": true, ...}`.
3. Open a Render shell (or one-off command) on the staging instance and verify the mount + write a harmless marker file:
   ```bash
   mount | grep /app/data
   echo "persistence-probe-$(date -u +%Y%m%dT%H%M%SZ)" > /app/data/.persistence_check
   ```
4. Trigger a **Manual Deploy -> Deploy latest commit** (or service restart) in Render without deleting the disk.
5. After `/readyz` returns `200` again, inspect `/app/data/.persistence_check`:
   ```bash
   cat /app/data/.persistence_check
   ```
   Verify the exact timestamp string survived the container replacement.
6. Remove the temporary marker:
   ```bash
   rm -f /app/data/.persistence_check
   ```
7. Confirm no real Zoom/Google/Telegram data was ever configured on staging.

---

## 20. Inspecting Logs Safely

- Read logs via Render Dashboard (**Logs** tab), `docker logs <container>`, or `/app/data/bot.log`.
- Startup and error logs report check outcomes and sanitized identifiers without printing full secrets (`UNDO_OWNERSHIP_HMAC_SECRET`, tokens, service-account private keys). Never `echo` environment variables or paste raw log excerpts without reviewing for URL query tokens or webhook URLs.

---

## 21. Recovery Procedures When `/readyz` Fails (`503`)

Inspect `/readyz` JSON response `checks`:

- **`state: false` ("not a mounted persistent disk")**: Attach a Render Disk at `/app/data` (Starter plan or higher) or pass `-v <host_dir>:/app/data` in Docker.
- **`state: false` ("Incomplete restore transaction journal present")**: Restart the single bot process so `recover_incomplete_restore()` automatically finishes rolling back or cleaning up the interrupted restore transaction. Do not delete files blindly before reviewing logs.
- **`undo_ownership: false`**: Regenerate a 64-hex secret via `secrets.token_hex(32)` and verify there are no quotes/spaces around `UNDO_OWNERSHIP_HMAC_SECRET`.
- **`routing: false`**: Fix missing/non-contiguous Parts, `YOUR_...` placeholders, duplicate `folder_id`s, or duplicate `index_file_id`s in `PART_ROUTING_JSON`.
- **`telegram: false`**: Verify `TELEGRAM_BOT_TOKEN`, numeric `TELEGRAM_CHAT_ID`, and positive numeric `TELEGRAM_AUTHORIZED_USER_IDS`.
- **Startup refuses due to `.bot_runtime.lock`**: Confirm no other bot container/process is running against the same `DATA_DIR`.

---

## 22. Avoiding Accidental Duplicate Processing & Handling Restored Backups

- Run strictly **one** bot process (`python bot_runtime.py --bot`) per `DATA_DIR` (`Procfile` defines `web`/`worker` options—never enable both simultaneously on the same filesystem).
- After `/restore`, restored recordings intentionally appear as `needs_revalidation` and are **not hidden**. Run `/run` in Telegram: recordings whose live Drive video, ownership metadata, and configured index link still verify are re-promoted cleanly without re-uploading videos.

---

## 23. Operations That Must NEVER Be Performed Manually

- Never commit `.env`, `credentials.json`, `token*.json`, `service_account.json`, `processed.json`, `undo_history.json`, `.bot_runtime.lock`, or `.restore_tx*`.
- Never place `UNDO_OWNERSHIP_HMAC_SECRET` inside a backup ZIP, index file, `processed.json`, or `undo_history.json`.
- Never manually edit `processed.json`, `undo_history.json`, or delete `.restore_tx_journal.json` while the bot is running (or without understanding crash recovery).
- Never replace or move a Part's configured index file (native Google Doc or binary `.docx`) outside its `folder_id` without updating `PART_ROUTING_JSON`.
- Never strip `appProperties` (`zoom_drive_owner`, `zoom_drive_op_id`, `zoom_drive_dest_id`) from bot-uploaded videos if you want `/undo` to remain capable of trashing them.
- Never scale container replicas > 1 against local `/app/data` disk or set `REQUIRE_PERSISTENT_STORAGE=false` in Docker/Render production deployments.
