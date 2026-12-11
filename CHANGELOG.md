# Changelog - v2.1

## Critical
- **Concurrent updates enabled** (`main.py`): `/cancel`, the cancel button and other users are no longer blocked while a download runs.
- **Stuck "active download" flag fixed**: new `download_session()` context manager claims/releases the slot atomically (also for playlists, which previously never released it and had no guard). A cancelled session can no longer clear a newer one.
- **Pipe deadlock fixed** (`downloader.py`): asyncio subprocesses + `communicate()`; `--no-progress`.
- **Cookie paths unified**: `/setcookie` and `/getcookie` use `COOKIES_PATH`; atomic write, backup, Netscape-format validation, 2 MB limit; cookies in command arguments are refused (and the message deleted).

## High
- `search_videos()` implemented (search works).
- Audio (MP3) and thumbnail options really download audio/thumbnail; playlist audio sends audio.
- Download history is recorded (single + playlist).
- Cleanup timers applied to single downloads; timers are kept referenced; stale files swept on startup.
- Upload limit enforced (`MAX_UPLOAD_MB`, 50 by default) with `FileTooLarge`; long upload timeouts; optional self-hosted Bot API.
- Playlist resume really resumes after restart; interrupted tasks stay `in_progress` on shutdown; stale cancelled tasks are never resumed.
- `_clean_download_dir()` no longer wipes the user's directory before each download; files are named per video and removed individually; output path comes from `--print after_move:filepath`.

## Medium
- Single quality table (`config.QUALITY_OPTIONS`); `--ffmpeg-location` passed; JPEG thumbnails shrunk for Telegram.
- HTML parse mode with escaping everywhere (titles with `_`/`*` no longer break messages).
- Playlist title/uploader taken from entries; more precise `get_error_message`.
- DB: column whitelists, `INSERT OR IGNORE`, WAL, purge of old finished tasks.
- Cancel is non-blocking (SIGTERM, SIGKILL fallback after 5 s).
- Each yt-dlp run uses a private copy of cookies.txt.
- `ADMIN_ID` moved to environment; max concurrent downloads limited by a semaphore (default 4).

## Migration
1. Add `ADMIN_ID=<your telegram id>` (and optionally `ADMIN_IDS`) to `.env`. **Without it admin commands are disabled.**
2. Rotate the exposed cookies (log out the Google session, export fresh cookies from a throwaway account).
3. `pip install -r requirements.txt` (`aiofiles` is no longer needed). No database schema change.
4. Existing `in_progress` tasks will be resumed on first start (set `RESUME_ENABLED=false` to mark them failed instead).
5. If you use a self-hosted Bot API server: set `BOT_API_BASE_URL`, `MAX_UPLOAD_MB`.
