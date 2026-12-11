"""
Shared helper for sending downloaded media to Telegram (video / audio / thumbnail).
Used by both the single-video flow (main.py) and the playlist flow.
"""

import logging
from pathlib import Path
from typing import List, Optional

from telegram.error import BadRequest

from config import UPLOAD_TIMEOUT
from downloader import VideoMetadata
from utils import truncate_text

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 1024


def _upload_kwargs() -> dict:
    # PTB's default write timeout (5 s) is far too short for large uploads.
    return {
        "read_timeout": UPLOAD_TIMEOUT,
        "write_timeout": UPLOAD_TIMEOUT,
        "connect_timeout": 30,
        "pool_timeout": 30,
    }


def result_files(metadata: Optional[VideoMetadata]) -> List[Optional[Path]]:
    """All files produced by a download (for cleanup)."""
    if not metadata:
        return []
    return [metadata.video_path, metadata.audio_path, metadata.thumbnail_path]


def primary_file(metadata: Optional[VideoMetadata], kind: str) -> Optional[Path]:
    if not metadata:
        return None
    if kind == "audio":
        return metadata.audio_path
    if kind == "thumb":
        return metadata.thumbnail_path
    return metadata.video_path


async def send_result(bot, chat_id: int, metadata: VideoMetadata, kind: str, caption: str = "") -> None:
    """Send the downloaded file. kind is 'video', 'audio' or 'thumb'. Captions are plain text."""
    caption = truncate_text(caption or metadata.title, CAPTION_LIMIT)
    kwargs = _upload_kwargs()

    if kind == "audio":
        await bot.send_audio(
            chat_id=chat_id,
            audio=metadata.audio_path,
            title=truncate_text(metadata.title, 64),
            performer=truncate_text(metadata.uploader, 64),
            duration=metadata.duration or None,
            caption=caption,
            **kwargs,
        )
    elif kind == "thumb":
        try:
            await bot.send_photo(chat_id=chat_id, photo=metadata.thumbnail_path, caption=caption, **kwargs)
        except BadRequest as e:
            # e.g. image dimensions rejected by sendPhoto: fall back to a document (original quality)
            logger.info(f"send_photo failed ({e}); falling back to send_document")
            await bot.send_document(chat_id=chat_id, document=metadata.thumbnail_path, caption=caption, **kwargs)
    else:
        thumb = metadata.thumbnail_path if metadata.thumbnail_path and metadata.thumbnail_path.exists() else None
        await bot.send_video(
            chat_id=chat_id,
            video=metadata.video_path,
            thumbnail=thumb,
            caption=caption,
            duration=metadata.duration,
            width=metadata.width,
            height=metadata.height,
            supports_streaming=True,
            **kwargs,
        )
