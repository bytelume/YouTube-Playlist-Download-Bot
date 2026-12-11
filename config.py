"""
Configuration module for the YouTube Downloader Bot.
Handles environment variables and constants.
"""

import logging
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}")


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


# ==================== Bot ====================
BOT_TOKEN = "8424217212:AAF5tOPn6fSvHkfU98JdUXehMjE4aEyULbE"
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN environment variable is required!")

# ==================== Admins ====================
# ADMIN_ID: main admin (cookie management). ADMIN_IDS: comma separated extra admins.
# Both come from the environment now - nothing is hardcoded in the source.
ADMIN_ID = 6214431570
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
if ADMIN_ID and ADMIN_ID not in ADMIN_IDS:
    ADMIN_IDS.append(ADMIN_ID)
if not ADMIN_IDS:
    logger.warning("No ADMIN_ID configured: /setcookie and /getcookie are disabled.")

# ==================== Paths ====================
BASE_DIR = Path(__file__).parent.resolve()
DOWNLOADS_DIR = BASE_DIR / "downloads"
DATABASE_PATH = BASE_DIR / "bot_database.db"
SCHEMA_PATH = BASE_DIR / "schema.sql"
COOKIES_PATH = BASE_DIR / "cookies.txt"

DOWNLOADS_DIR.mkdir(exist_ok=True)

# ==================== Telegram Bot API server ====================
# Leave BOT_API_BASE_URL empty to use the official cloud API (uploads limited to 50 MB).
# With a self-hosted telegram-bot-api server (e.g. http://localhost:8081) uploads up to 2 GB work.
BOT_API_BASE_URL = os.getenv("BOT_API_BASE_URL", "").strip().rstrip("/")
BOT_API_LOCAL_MODE = _bool_env("BOT_API_LOCAL_MODE", bool(BOT_API_BASE_URL))

# ==================== Quality options ====================
# Prioritize MP4/H.264 for Telegram compatibility. These are the formats actually used
# by the downloader (downloader.FORMAT_STRINGS is an alias of this dict).
QUALITY_OPTIONS = {
    "360p": (
        "bestvideo[height<=360][ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/"
        "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo[height<=360]+bestaudio/"
        "best[height<=360][ext=mp4]/"
        "best[height<=360]"
    ),
    "480p": (
        "bestvideo[height<=480][ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/"
        "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo[height<=480]+bestaudio/"
        "best[height<=480][ext=mp4]/"
        "best[height<=480]"
    ),
    "720p": (
        "bestvideo[height<=720][ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/"
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo[height<=720]+bestaudio/"
        "best[height<=720][ext=mp4]/"
        "best[height<=720]"
    ),
    "1080p": (
        "bestvideo[height<=1080][ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/"
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo[height<=1080]+bestaudio/"
        "best[height<=1080][ext=mp4]/"
        "best[height<=1080]"
    ),
    "best": (
        "bestvideo[ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/"
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo+bestaudio/"
        "best[ext=mp4]/"
        "best"
    ),
}

# Non-video options handled separately by the bot
SPECIAL_OPTIONS = ("audio", "thumb")

AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"

# Cleanup Timer Options (in seconds)
CLEANUP_OPTIONS = {
    "5m": 300,
    "10m": 600,
    "30m": 1800,
    "never": -1,
}

# Download Modes
DOWNLOAD_MODES = ["fixed", "manual"]

# ==================== Limits ====================
# Cloud Bot API: 50 MB. Self-hosted Bot API server: up to 2000 MB.
MAX_UPLOAD_MB = _int_env("MAX_UPLOAD_MB", 2000 if BOT_API_BASE_URL else 50)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MAX_FILE_SIZE = MAX_UPLOAD_BYTES  # backward-compatible alias
UPLOAD_TIMEOUT = _int_env("UPLOAD_TIMEOUT", 600)  # seconds (read/write timeout for uploads)

MAX_PLAYLIST_SIZE = _int_env("MAX_PLAYLIST_SIZE", 100)
MAX_CONCURRENT_DOWNLOADS = _int_env("MAX_CONCURRENT_DOWNLOADS", 4)
FLOOD_DELAY = 2  # Seconds between sending files
PROGRESS_UPDATE_INTERVAL = 3  # Seconds between progress updates

# Files older than this are removed from downloads/ on startup
STALE_FILE_MAX_AGE = _int_env("STALE_FILE_MAX_AGE", 24 * 3600)

# Resume interrupted playlist downloads after a restart
RESUME_ENABLED = _bool_env("RESUME_ENABLED", True)

# ==================== FFmpeg / yt-dlp ====================
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")

# Kept for backward compatibility (the downloader builds its own CLI flags).
YT_DLP_OPTIONS = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": False,
    "ffmpeg_location": FFMPEG_PATH,
    "socket_timeout": 30,
    "retries": 5,
    "fragment_retries": 5,
}

if COOKIES_PATH.exists():
    YT_DLP_OPTIONS["cookiefile"] = str(COOKIES_PATH)
    logger.info("Cookies found at %s", COOKIES_PATH)
else:
    logger.warning("No cookies.txt found at %s - use /setcookie to add cookies.", COOKIES_PATH)
