# 🎬 Advanced YouTube & Playlist Downloader Bot v2.1

Asynchronous Telegram bot for downloading YouTube videos, audio, thumbnails and playlists.

## Features
- Video in 360p–1080p/Best (H.264/MP4 preferred), MP3 audio, thumbnail download
- Playlists with range selection; **resume after restart** (continues from the last finished video)
- YouTube search, persistent per-user settings, download history
- Working `/cancel` (updates are processed concurrently; the yt-dlp process group is killed)
- Automatic cleanup (per-user timer + stale-file sweep on startup)

## Setup
Requirements: Python 3.10+, FFmpeg, Node.js (yt-dlp JS challenge runtime), Linux/macOS (process-group control uses POSIX APIs).

```bash
pip install -r requirements.txt
cp .env.example .env      # set BOT_TOKEN and ADMIN_ID
python main.py
```

Cookies: upload `cookies.txt` (Netscape format) to the bot and reply to it with `/setcookie` (admin only).
Never commit `cookies.txt` or `.env`.

## Upload limits
The cloud Bot API accepts uploads up to **50 MB**; larger files are rejected with a clear message.
For up to 2 GB run a self-hosted `telegram-bot-api` server and set `BOT_API_BASE_URL` (and `MAX_UPLOAD_MB`).

## Tests
```bash
python -m pytest -q tests     # fully offline, uses a fake yt-dlp
```
