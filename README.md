# Zoom-to-Drive Automation

An automated pipeline that fetches Zoom cloud recordings, routes them through a Telegram approval bot, streams approved videos directly to Google Drive (bypassing local disk storage), and updates configured tracking indexes (binary `.docx` files or native Google Docs) with the uploaded video links.

## Features

- **Automated Zoom Recording Fetching**: Retrieves recent Zoom cloud recordings via Server-to-Server OAuth
- **Telegram Approval Workflow**: Interactive inline keyboard for manual categorization and approval
- **Direct Streaming**: Uploads videos directly from Zoom to Google Drive without local storage
- **Multi-Account Support**: Routes different class videos to different Google Drive accounts
- **Auto-Session Numbering**: Automatically detects next session number in Drive folders
- **Index Integration**: Updates binary Word documents or native Google Docs with hyperlinks to uploaded videos
- **Undo Functionality**: Rollback uploads and index changes via Telegram commands
- **Resumable Uploads**: Handles network interruptions with automatic retry and resume

## Tech Stack

- **Language**: Python 3.9+
- **Core Libraries**:
  - `google-api-python-client` - Google Drive API
  - `python-docx` - Word document manipulation
  - `requests` - HTTP streaming and API calls
- **Deployment**: Railway & Render (continuous deployment via GitHub)

## Project Structure

```
zoom-drive/
├── bot_runtime.py       # Bot runtime, command dispatch, and CLI entrypoint
├── standard_upload.py   # Standard Zoom recording approval/upload workflow
├── multi_upload.py      # Multi-folder recording selection/upload workflow
├── undo_admin.py        # Undo and state administration workflow
├── config.py            # Configuration and environment variables
├── zoom_api.py          # Zoom Server-to-Server OAuth and recording fetch
├── drive_api.py         # Google Drive OAuth and resumable upload
├── telegram_bot.py      # Telegram bot with inline keyboards
├── docx_updater.py      # Recording-index dispatcher and binary DOCX updater
├── gdocs_updater.py     # Native Google Docs index updater
├── state.py             # Processed recording state persistence
├── undo_store.py        # Undo history management
├── models.py            # Data models (Recording, ApprovalRequest)
├── utils.py             # Utility functions
├── auth_all.py          # Local authentication helper
├── requirements.txt     # Python dependencies
├── .env.example         # Environment variable template
└── tests/               # Test files
```

## Installation

### Prerequisites

- Python 3.9 or higher
- Zoom Server-to-Server OAuth app credentials
- Telegram bot token
- Google Drive OAuth credentials (one per account)

### Local Setup

1. **Clone the repository**:
   ```bash
   git clone <your-repo-url>
   cd zoom-drive
   ```

2. **Create virtual environment**:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables**:
   ```bash
   cp .env.example .env
   # Edit .env with your credentials
   ```

5. **Authenticate Google accounts** (local development only):
   ```bash
   python auth_all.py
   ```
   This will generate `token_*.json` files for each Google account.

## Configuration

### Environment Variables

Create a `.env` file with the following variables:

#### Zoom Credentials
```env
ZOOM_ACCOUNT_ID=your_zoom_account_id
ZOOM_CLIENT_ID=your_zoom_client_id
ZOOM_CLIENT_SECRET=your_zoom_client_secret
ZOOM_USER_ID=your_zoom_user_id_or_email
```

#### Telegram
```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
TELEGRAM_CHAT_ID=your_telegram_chat_id
```

#### Google Drive (Separate Grade Accounts + Explicit Part Destinations)
```env
# OAuth tokens (for local development with file-based auth)
GOOGLE_TOKEN_G10_JSON='{"token":"..."}'
GOOGLE_TOKEN_G9_JSON='{"token":"..."}'

# Required: replace every placeholder with manually verified Drive IDs.
# Each Part has its own video folder and index file ID (native Google Docs or binary DOCX).
PART_ROUTING_JSON={"G9":{"1":{"folder_id":"VERIFIED_G9_PART1_FOLDER_ID","index_file_id":"VERIFIED_G9_PART1_INDEX_ID"}},"G10":{"1":{"folder_id":"VERIFIED_G10_PART1_FOLDER_ID","index_file_id":"VERIFIED_G10_PART1_INDEX_ID"}}}

# Do not set g9/g10 as destination IDs. These historical values are not assumed to be roots or Parts.
```

#### Optional Settings
```env
LOOKBACK_DAYS=7
LOCAL_TIMEZONE=Africa/Cairo
UPLOAD_CHUNK_MB=16
UNDO_DELETE_PERMANENTLY=0
MAX_RETRIES=6
BACKOFF_BASE_SECONDS=2
BACKOFF_MAX_SECONDS=60
HTTP_TIMEOUT_SECONDS=120
ZOOM_RATE_LIMIT=10
```

### Grade, cumulative Session, and Part routing

`FOLDERS` in `config.py` defines the Grade-specific account/token profile and keyword classification only. It is not a source of Drive destination IDs.

The cumulative session formula is:

`part_number = floor((session_number - 1) / sessions_per_part) + 1`

- G9 has 4 sessions per Part (G9 S14 → Part 4).
- G10 has 10 sessions per Part (G10 S27 → Part 3).
- Session numbers never reset at a Part boundary.

`PART_ROUTING_JSON` is mandatory for both Grades. Its schema is an object keyed by Grade and numeric Part:

```json
{
  "G9": {
    "1": {"folder_id": "VERIFIED_G9_PART1_FOLDER_ID", "index_file_id": "VERIFIED_G9_PART1_INDEX_ID"},
    "2": {"folder_id": "VERIFIED_G9_PART2_FOLDER_ID", "index_file_id": "VERIFIED_G9_PART2_INDEX_ID"}
  },
  "G10": {
    "1": {"folder_id": "VERIFIED_G10_PART1_FOLDER_ID", "index_file_id": "VERIFIED_G10_PART1_INDEX_ID"}
  }
}
```

Every Part key must be contiguous from `1`, and every destination must specify both IDs. Operators must manually verify each folder ID and index file ID in Google Drive. The bot refuses missing mappings; it does not fall back to a Grade folder or create Part folders.

Both binary `.docx` indexes and native Google Docs (`application/vnd.google-apps.document`) are supported for writing. The configured `index_file_id` must be a non-trashed file inside the Part's `folder_id`; its MIME type is auto-detected, and the intended Session row/link is verified after writing.

### Upload lifecycle

Each `(recording_key, Grade:Part)` destination is stored independently. Upload success and index completion are separate: a destination is fully verified only after the video has a verifiable Drive file ID and its intended index URL has been read back successfully. If the video succeeded but the index failed, the next run retries the index using the stored Drive file ID; it does not upload a duplicate video.

Legacy `processed.json` entries remain readable. New destination records are nested under `_destinations`; state writes are atomic.

### Undo safety

Undo only trashes a video when its entry explicitly proves that the current operation created it. Files reported as pre-existing, and legacy entries without ownership metadata, are not deleted. The default is to move bot-created files to the Drive Bin. Permanent deletion requires both `UNDO_DELETE_PERMANENTLY=1` and `UNDO_PERMANENT_DELETE_CONFIRM=I_UNDERSTAND_PERMANENT_DELETE`, plus a clearly labelled second confirmation in Telegram.

`/reset` requires a confirmation and saves a timestamped backup of `processed.json`; it does not clear Undo history.

## Usage

### One-Shot Mode (Terminal)

Process recordings from the last 7 days:
```bash
python bot_runtime.py
```

Process recordings from the last 30 days:
```bash
python bot_runtime.py --days 30
```

Dry run (fetch and prompt only, no upload):
```bash
python bot_runtime.py --dry-run
```

### Bot Mode (Persistent)

Run as a persistent Telegram bot:
```bash
python bot_runtime.py --bot
```

#### Telegram Commands

- `/run` - Process last 7 days
- `/run 30` - Process last N days
- `/run --dry` - Dry run (no uploads)
- `/multi` - Upload same recording to multiple folders
- `/undo` - Undo a recent upload + index link
- `/status` - Show processed recordings count
- `/stats` - Detailed statistics
- `/reset` - Back up and clear processed state after confirmation
- `/backup` - Download state backup
- `/restore` - Upload backup file to restore state
- `/help` - Show available commands

### Railway Deployment

1. **Push to GitHub**:
   ```bash
   git add .
   git commit -m "Deploy to Railway"
   git push
   ```

2. **Configure Railway Variables**:
   - Go to Railway Dashboard → Variables
   - Add all environment variables from `.env`
   - For Google tokens, paste the JSON content as strings (not file paths)
   - Set `PART_ROUTING_JSON` using manually verified video-folder and index IDs for every configured Grade/Part. Do not use historical `g9`/`g10` variables as upload destinations.

3. **Configure Persistent Storage** (recommended):
   - Railway's filesystem is ephemeral unless a Volume is attached.
   - **Add a Railway Volume** mounted to `/app/data` to persist state files:
     - Go to Railway Dashboard → Your Project → Variables
     - Scroll to "Volumes" section
     - Click "New Volume"
     - Set mount path to `/app/data`
     - Select volume size (e.g., 1GB is sufficient for state files)
   - This ensures `processed.json` and `undo_history.json` survive redeployments
   - Set `DATA_DIR=/app/data` after the Volume is mounted. The path alone does not make container storage persistent.
   - Alternative: Use Railway's built-in database (PostgreSQL/Redis) for state persistence

3. **Deploy**:
   - Railway will auto-deploy from GitHub
   - The bot will start automatically

### Render Deployment

You can deploy `zoom-drive` to Render either as a **Web Service** (eligible for Render's Free tier) or as a **Background Worker** (Render Starter plan).

#### Method 1: Render Blueprint (Easiest — 1-Click)

1. **Push your code to GitHub**, including `render.yaml`.
2. Log into the [Render Dashboard](https://dashboard.render.com).
3. Click **New +** → **Blueprint**.
4. Connect your GitHub repository.
5. Render will automatically parse `render.yaml` and prompt you to input the environment variables (Zoom credentials, Telegram tokens, Google tokens, `PART_ROUTING_JSON`).
6. Click **Apply** to deploy!

#### Method 2: Manual Dashboard Setup

1. **Create Service**:
   - Go to [dashboard.render.com](https://dashboard.render.com) → **New +** → **Web Service** (or **Background Worker**).
   - Connect your GitHub repository.
2. **Configure Runtime**:
   - **Runtime**: `Docker` (recommended, includes FFmpeg) or `Python 3`.
   - **Build Command** (if Python runtime): `pip install -r requirements.txt`
   - **Start Command** (if Python runtime): `python -u bot_runtime.py --bot`
   - **Health Check Path** (if Web Service): `/readyz` (container `HEALTHCHECK`: `/livez`; diagnostic endpoint: `/health`)
3. **Configure Environment Variables**:
   Under the **Environment** tab, add your credentials:
   - `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET`, `ZOOM_USER_ID`
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
   - `PART_ROUTING_JSON` (operator-verified Part video-folder and index IDs)
   - `GOOGLE_TOKEN_G10_JSON`, `GOOGLE_TOKEN_G9_JSON`, etc. (paste JSON string directly)
   - `ENABLE_HEALTH_CHECK=true`
   - `DATA_DIR=/app/data` (the path must be backed by an attached persistent disk for durable state)
4. **Persistent Storage (Render Disks)**:
   - To preserve state files (`processed.json`, `undo_history.json`) across deploys:
   - Go to service **Settings** → **Disks** → **Add Disk**.
   - **Name**: `zoom-drive-data`
   - **Mount Path**: `/app/data`
   - **Size**: `1 GB`
   *(Note: Disks require Render Starter plan or higher).*

#### Render Free Tier Considerations
- **Sleep prevention**: Render free Web Services spin down after 15 minutes of HTTP inactivity (Note: Render persistent disks require Starter plan or higher). If running without sleep prevention in polling mode, ping `https://<your-render-app>.onrender.com/livez` (or `/readyz`). See [OPERATOR_GUIDE.md](OPERATOR_GUIDE.md) for full deployment, backup/restore, HMAC key rotation, and persistent-disk verification procedures.
- **Webhook mode**: Alternatively, enable Telegram Webhook mode (`TELEGRAM_USE_WEBHOOK=true` and `TELEGRAM_WEBHOOK_URL=https://<your-render-app>.onrender.com/webhook/<bot_token>`). Telegram will send updates directly as HTTP requests to Render, automatically waking up the container!

## Data Flow

1. **Fetch**: `standard_upload.py` queries `zoom_api.py` for recent recordings
2. **Filter**: Skips recordings already in `processed.json`
3. **Approve**: Sends interactive messages to Telegram for user decision
4. **Stream**: If approved, streams video directly from Zoom to Google Drive in chunks
5. **Update**: On successful upload, updates the configured index file with the video hyperlink

## Railway Deployment Notes

### Ephemeral Filesystem
Railway's filesystem is ephemeral - files are lost on each deployment. This affects:
- `processed.json` - tracking which recordings have been processed
- `undo_history.json` - undo functionality

**Solutions**:
1. **Recommended**: Add a Railway Volume mounted to `/app/data` for persistent storage
   - Navigate to Railway Dashboard → Your Project → Settings → Volumes
   - Create a new volume with mount path `/app/data`
   - Set `DATA_DIR=/app/data` only when the persistent disk is attached.
   - This ensures `processed.json` and `undo_history.json` survive redeployments
2. **Alternative**: Use Railway's built-in database (PostgreSQL/Redis) for state persistence
3. **Accept limitation**: State resets on each deploy (recordings may be re-processed)

### Environment Variables
All configuration must be set as Railway environment variables:
- Zoom credentials (ZOOM_ACCOUNT_ID, ZOOM_CLIENT_ID, ZOOM_CLIENT_SECRET, ZOOM_USER_ID)
- Telegram credentials (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
- `PART_ROUTING_JSON` (operator-verified Grade/Part video-folder and index IDs)
- Google OAuth tokens as JSON strings (GOOGLE_TOKEN_G10_JSON, etc.)

## Development Conventions

- **No Local Storage**: Videos are streamed directly; never buffer full files to disk
- **Multi-Account**: Different classes upload to different Google accounts
- **Security**: OAuth tokens are excluded from git; cloud deployments use environment variables
- **Fail-Safes**: Resumable upload implements backoff/retries for HTTP 429 and 5xx errors

## Troubleshooting

### Zoom API Errors

**Error**: "Zoom rejected credentials (HTTP 401)"
- **Solution**: Verify `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, and `ZOOM_CLIENT_SECRET` are correct

### Google Drive Auth Errors

**Error**: "Google Drive auth failed"
- **Solution**: 
  - Local: Run `python auth_all.py` to regenerate tokens
  - Railway: Verify token JSON strings are correctly formatted in environment variables

### Index Update Failures

**Error**: "No row for session X"
- **Solution**: Ensure the configured index file has a table with a "Session #" column matching the session number

### Telegram Not Responding

**Error**: Bot doesn't send messages
- **Solution**: Verify `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are correct

### Upload Interrupted

**Error**: "Zoom download interrupted"
- **Solution**: The system will automatically retry. If persistent, check network connectivity and Zoom API status

## Testing

Run existing tests:
```bash
python -m pytest tests/
```

## Security Notes

- Never commit `.env`, `credentials.json`, or `token_*.json` files
- Use Railway's encrypted environment variables for cloud deployments
- Rotate OAuth tokens periodically
- Limit Telegram bot to authorized chat IDs only

## License

[Add your license here]

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests for new functionality
5. Submit a pull request

## Support

For issues or questions, please open an issue on GitHub or contact the maintainers.
