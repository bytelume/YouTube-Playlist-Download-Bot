"""
Utility functions for the YouTube Downloader Bot.
"""

import re
import os
import html
import time
import asyncio
import hashlib
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Tuple, Set
import logging

from config import DOWNLOADS_DIR, MAX_FILE_SIZE

logger = logging.getLogger(__name__)

# Strong references to fire-and-forget tasks (otherwise they can be garbage-collected).
_background_tasks: Set[asyncio.Task] = set()


def generate_task_id(user_id: int, url: str) -> str:
    """Generate unique task ID."""
    timestamp = datetime.now().isoformat()
    data = f"{user_id}:{url}:{timestamp}"
    return hashlib.md5(data.encode()).hexdigest()[:16]


def is_youtube_url(text: str) -> bool:
    """Check if text is a YouTube URL."""
    youtube_patterns = [
        r'(https?://)?(www\.)?youtube\.com/watch\?v=[\w-]+',
        r'(https?://)?(www\.)?youtube\.com/playlist\?list=[\w-]+',
        r'(https?://)?(www\.)?youtu\.be/[\w-]+',
        r'(https?://)?(www\.)?youtube\.com/shorts/[\w-]+',
        r'(https?://)?(www\.)?youtube\.com/live/[\w-]+',
    ]
    return any(re.search(pattern, text) for pattern in youtube_patterns)


def is_playlist_url(url: str) -> bool:
    """Check if URL is a YouTube playlist."""
    playlist_patterns = [
        r'youtube\.com/playlist\?list=[\w-]+',
        r'youtube\.com/watch\?.*list=[\w-]+',
    ]
    return any(re.search(pattern, url) for pattern in playlist_patterns)


def extract_video_id(url: str) -> Optional[str]:
    """Extract video ID from YouTube URL."""
    patterns = [
        r'youtube\.com/watch\?v=([\w-]+)',
        r'youtu\.be/([\w-]+)',
        r'youtube\.com/shorts/([\w-]+)',
        r'youtube\.com/live/([\w-]+)',
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def extract_playlist_id(url: str) -> Optional[str]:
    """Extract playlist ID from YouTube URL."""
    match = re.search(r'list=([\w-]+)', url)
    return match.group(1) if match else None


def parse_range_string(range_str: str, max_value: int) -> Tuple[Set[int], Optional[str]]:
    """
    Parse range string like '1-10, 15, 20-25' into set of indices.
    Returns (set of indices, error message or None).
    """
    indices = set()

    if range_str.lower().strip() == 'all':
        return set(range(1, max_value + 1)), None

    parts = range_str.replace(' ', '').split(',')

    for part in parts:
        if not part:
            continue

        if '-' in part:
            try:
                start, end = part.split('-', 1)
                start = int(start)
                end = int(end)

                if start > end:
                    return set(), f"Invalid range: {start}-{end}"
                if start < 1 or end > max_value:
                    return set(), f"Range {start}-{end} out of bounds (1-{max_value})"

                indices.update(range(start, end + 1))
            except ValueError:
                return set(), f"Invalid range format: {part}"
        else:
            try:
                num = int(part)
                if num < 1 or num > max_value:
                    return set(), f"Index {num} out of bounds (1-{max_value})"
                indices.add(num)
            except ValueError:
                return set(), f"Invalid number: {part}"

    return indices, None


def format_size(size_bytes: Optional[int]) -> str:
    """Format file size in human-readable format."""
    size_bytes = size_bytes or 0
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def format_duration(seconds: int) -> str:
    """Format duration in human-readable format."""
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds}s"
    elif seconds < 3600:
        minutes = seconds // 60
        secs = seconds % 60
        return f"{minutes}m {secs}s"
    else:
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        return f"{hours}h {minutes}m"


def create_progress_bar(current: int, total: int, length: int = 10) -> str:
    """Create a text-based progress bar."""
    if total == 0:
        return "░" * length

    percentage = current / total
    filled = int(length * percentage)
    bar = "█" * filled + "░" * (length - filled)
    return bar


def sanitize_filename(filename: str, max_length: int = 100) -> str:
    """Sanitize filename for safe storage."""
    invalid_chars = '<>:"/\\|?*'
    for char in invalid_chars:
        filename = filename.replace(char, '_')

    filename = re.sub(r'_+', '_', filename)

    if len(filename) > max_length:
        name, ext = os.path.splitext(filename)
        filename = name[:max_length - len(ext)] + ext

    return filename.strip()


def get_user_download_dir(user_id: int) -> Path:
    """Get user-specific download directory."""
    user_dir = DOWNLOADS_DIR / str(user_id)
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir


async def cleanup_file(filepath: Path, delay: int = 0) -> None:
    """Delete file after optional delay."""
    if delay > 0:
        await asyncio.sleep(delay)

    try:
        if filepath.exists():
            filepath.unlink()
            logger.info(f"Cleaned up file: {filepath}")
    except Exception as e:
        logger.error(f"Failed to cleanup file {filepath}: {e}")


def schedule_cleanup(filepaths: List[Optional[Path]], delay: int) -> None:
    """
    Apply the user's cleanup timer to files.
    delay < 0  -> never delete (user chose 'Never')
    delay == 0 -> delete as soon as possible
    delay > 0  -> delete after `delay` seconds
    Tasks are kept referenced so they are not garbage-collected.
    """
    if delay is None or delay < 0:
        return
    for path in filepaths:
        if not path:
            continue
        task = asyncio.create_task(cleanup_file(Path(path), delay))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


def sweep_old_files(max_age_seconds: int, base_dir: Optional[Path] = None) -> int:
    """
    Remove files older than max_age_seconds under the downloads directory.
    Covers files whose in-memory cleanup timers were lost on restart. Returns count removed.
    """
    base = Path(base_dir) if base_dir else DOWNLOADS_DIR
    if not base.exists():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for path in base.rglob("*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as e:
            logger.warning(f"Could not sweep {path}: {e}")
    return removed


async def cleanup_user_directory(user_id: int) -> None:
    """Clean up all files in user's download directory."""
    user_dir = get_user_download_dir(user_id)

    for file in user_dir.iterdir():
        try:
            if file.is_file():
                file.unlink()
        except Exception as e:
            logger.error(f"Failed to delete {file}: {e}")


async def get_file_size(filepath: Path) -> int:
    """Get file size asynchronously."""
    return filepath.stat().st_size


def truncate_text(text: str, max_length: int = 100) -> str:
    """Truncate text with ellipsis."""
    text = text or ""
    if len(text) <= max_length:
        return text
    return text[:max_length - 3] + "..."


def esc(text) -> str:
    """Escape text for Telegram HTML parse mode (the bot uses HTML, not Markdown)."""
    return html.escape(str(text if text is not None else ""), quote=False)


def escape_markdown(text: str) -> str:
    """Escape MarkdownV2 special characters (kept for backward compatibility)."""
    special_chars = ['_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']
    for char in special_chars:
        text = text.replace(char, f'\\{char}')
    return text
