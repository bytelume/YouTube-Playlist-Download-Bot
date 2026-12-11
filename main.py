"""
Main bot module - Advanced YouTube & Playlist Downloader Bot v2.1
With dynamic cookie management, concurrent update handling and resumable playlists.
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional, Tuple

# Logging must be configured before the project modules log anything on import.
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.FileHandler('bot.log'),
        logging.StreamHandler()
    ]
)

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from config import (
    BOT_TOKEN, ADMIN_IDS, COOKIES_PATH, QUALITY_OPTIONS, SPECIAL_OPTIONS,
    BOT_API_BASE_URL, BOT_API_LOCAL_MODE, RESUME_ENABLED, STALE_FILE_MAX_AGE,
)
from database import init_database, close_database, Database
from downloader import (
    YouTubeDownloader,
    get_error_message,
    cancel_download,
    is_process_active,
    clean_text,
)
from media import send_result, primary_file, result_files
from playlist_handler import PlaylistHandler, PLAYLIST_QUALITIES
from settings_handler import SettingsHandler
from search_handler import SearchHandler
from utils import (
    is_youtube_url,
    is_playlist_url,
    cleanup_file,
    schedule_cleanup,
    sweep_old_files,
    format_size,
    truncate_text,
    cleanup_user_directory,
)

logger = logging.getLogger(__name__)

db: Database = None
playlist_handler: PlaylistHandler = None
settings_handler: SettingsHandler = None
search_handler: SearchHandler = None

active_downloads = {}

VALID_VIDEO_OPTIONS = set(QUALITY_OPTIONS) | set(SPECIAL_OPTIONS)
MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024


# ==================== Download state ====================

class AlreadyActive(Exception):
    """The user already has a running download."""


def is_download_active(user_id: int) -> bool:
    entry = active_downloads.get(user_id)
    if entry and entry.get("active", False):
        return True
    if playlist_handler is not None and playlist_handler.has_active_task(user_id):
        return True
    return is_process_active(user_id)


def set_download_active(user_id: int, task_type: str = "video", downloader: YouTubeDownloader = None) -> dict:
    entry = {
        "active": True,
        "task_type": task_type,
        "downloader": downloader,
        "cancelled": False,
    }
    active_downloads[user_id] = entry
    return entry


def set_download_cancelled(user_id: int) -> None:
    entry = active_downloads.get(user_id)
    if entry:
        entry["active"] = False
        entry["cancelled"] = True
        if entry.get("downloader"):
            entry["downloader"].cancelled = True


def is_download_cancelled(user_id: int) -> bool:
    return user_id in active_downloads and active_downloads[user_id].get("cancelled", False)


def clear_download_status(user_id: int) -> None:
    active_downloads.pop(user_id, None)


@asynccontextmanager
async def download_session(user_id: int, task_type: str, downloader: YouTubeDownloader = None):
    """
    Atomically claim the user's download slot and always release it.
    There is no `await` between the check and the claim, so two concurrent updates
    for the same user cannot both pass. Only the entry this session created is removed,
    so a session that was cancelled never wipes a newer one.
    """
    if is_download_active(user_id):
        raise AlreadyActive()
    entry = set_download_active(user_id, task_type, downloader)
    try:
        yield entry
    finally:
        if active_downloads.get(user_id) is entry:
            del active_downloads[user_id]


def set_shared_cancel_flag(context: ContextTypes.DEFAULT_TYPE, user_id: int, value: bool) -> None:
    try:
        context.user_data['cancelled'] = value
    except Exception:
        pass
    try:
        context.application.user_data[user_id]['cancelled'] = value
    except Exception:
        pass


def get_shared_cancel_flag(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    try:
        if context.user_data.get('cancelled'):
            return True
    except Exception:
        pass
    try:
        if context.application.user_data.get(user_id, {}).get('cancelled'):
            return True
    except Exception:
        pass
    return False


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# ==================== Basic commands ====================

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await db.get_user_settings(user.id)

    welcome_text = (
        f"👋 Welcome, {user.first_name}!\n\n"
        "🎬 YouTube Downloader Bot v2.1\n\n"
        "📥 What I can do:\n"
        "• Download YouTube videos & playlists\n"
        "• Convert videos to MP3 audio\n"
        "• Download video thumbnails\n"
        "• Search YouTube videos\n"
        "• Cancel downloads anytime\n\n"
        "🔗 Send me:\n"
        "• YouTube video URL\n"
        "• YouTube playlist URL\n"
        "• Search query (text)\n\n"
        "⚙️ Use /settings to customize\n"
        "🛑 Use /cancel to stop downloads"
    )

    keyboard = [[
        InlineKeyboardButton("⚙️ Settings", callback_data="settings_open"),
        InlineKeyboardButton("📜 Help", callback_data="help"),
    ]]

    await update.message.reply_text(
        welcome_text,
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    help_text = (
        "📖 Help & Commands\n\n"
        "Commands:\n"
        "/start - Start the bot\n"
        "/settings - Configure preferences\n"
        "/history - View download history\n"
        "/cancel - ⛔ Stop current download\n"
        "/cleanup - Clear your downloads\n\n"
        "How to use:\n"
        "1️⃣ Send a YouTube URL\n"
        "2️⃣ Choose quality/format\n"
        "3️⃣ Wait for download\n"
        "4️⃣ Use /cancel to stop\n\n"
        "Playlists:\n"
        "• Send playlist URL\n"
        "• Choose 'All' or range\n"
        "• Use /cancel to stop\n\n"
        "Search:\n"
        "• Send text to search\n"
        "• Select from results"
    )

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(help_text)
    else:
        await update.message.reply_text(help_text)


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await settings_handler.show_settings(update, context)


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    history = await db.get_user_history(user_id, limit=10)

    if not history:
        await update.message.reply_text("📭 No download history yet.")
        return

    text = "📜 Recent Downloads:\n\n"

    for item in history:
        title = truncate_text(clean_text(item.get('video_title') or 'Unknown'), 40)
        file_type = item.get('file_type') or 'video'
        quality = item.get('quality') or 'N/A'
        size = format_size(item.get('file_size') or 0)

        emoji = {"audio": "🎵", "thumb": "🖼️"}.get(file_type, "📹")
        text += f"{emoji} {title}\n"
        text += f"   📊 {quality} | 💾 {size}\n\n"

    await update.message.reply_text(text)


async def _cancel_everything(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    """Stop every running or stale download of this user. Non-blocking."""
    set_shared_cancel_flag(context, user_id, True)
    set_download_cancelled(user_id)
    cancel_download(user_id)

    for task in await db.get_pending_tasks(user_id):
        await playlist_handler.cancel_download(task['task_id'])

    await cleanup_user_directory(user_id)
    clear_download_status(user_id)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    was_active = is_download_active(user_id)

    await _cancel_everything(context, user_id)

    if was_active:
        await update.message.reply_text(
            "🛑 Download Stopped!\n\n"
            "✅ Process killed & temp files cleaned!\n\n"
            "Send a new link to start again!"
        )
    else:
        await update.message.reply_text("ℹ️ You have no active download. Temp files were cleaned.")


async def cleanup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    await cleanup_user_directory(user_id)
    await update.message.reply_text("🧹 Your download directory has been cleaned.")


# ==================== Cookie management (admin) ====================

def validate_cookie_content(content: str) -> Tuple[bool, str]:
    """Check that the text looks like a Netscape cookies.txt (7 tab-separated fields per cookie)."""
    valid = 0
    useful = 0
    for raw in content.splitlines():
        line = raw.strip("\r\n")
        if not line.strip():
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.lstrip().startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) == 7:
            valid += 1
            if "youtube" in fields[0] or "google" in fields[0]:
                useful += 1
    if valid == 0:
        return False, (
            "No valid cookie lines found. The file must be in Netscape format "
            "(7 TAB-separated fields per line). Upload it as a file instead of pasting text."
        )
    if useful == 0:
        return False, "No youtube.com / google.com cookies found in this file."
    return True, f"{valid} cookies ({useful} for YouTube/Google)"


def write_cookies_atomically(content: str) -> None:
    """Back up the old file, then replace cookies.txt atomically (no half-written file)."""
    if COOKIES_PATH.exists():
        backup = COOKIES_PATH.with_name(COOKIES_PATH.name + ".backup")
        backup.write_bytes(COOKIES_PATH.read_bytes())
    tmp = COOKIES_PATH.with_name(COOKIES_PATH.name + ".tmp")
    tmp.write_text(content, encoding='utf-8')
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, COOKIES_PATH)


async def setcookie_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    if not is_admin(user_id):
        await update.message.reply_text(
            "⛔ Access Denied\n\n"
            "This command is only available to the bot administrator."
        )
        logger.warning(f"Unauthorized /setcookie attempt by user {user_id}")
        return

    reply = update.message.reply_to_message
    cookie_content = None
    source = "unknown"

    if reply and reply.document:
        document = reply.document
        file_name = document.file_name or "cookies.txt"

        if document.file_size and document.file_size > MAX_COOKIE_FILE_BYTES:
            await update.message.reply_text("❌ File is too large to be a cookies file.")
            return

        if not file_name.lower().endswith('.txt'):
            await update.message.reply_text(
                f"⚠️ File is not .txt: {file_name}\nProceeding anyway..."
            )

        temp_path = COOKIES_PATH.with_name(f"temp_cookies_{user_id}.txt")
        try:
            file = await context.bot.get_file(document.file_id)
            await file.download_to_drive(temp_path)
            cookie_content = temp_path.read_text(encoding='utf-8')
            source = f"file ({file_name})"
        except Exception as e:
            await update.message.reply_text(f"❌ Failed to read file:\n\n{str(e)[:200]}")
            logger.error(f"Cookie file download failed: {e}")
            return
        finally:
            try:
                temp_path.unlink()
            except OSError:
                pass

    elif reply and reply.text:
        cookie_content = reply.text
        source = "replied text message"

    elif context.args:
        # Cookies passed as command arguments end up in chat history and lose their TAB
        # separators, so this method is not supported. Remove the message if possible.
        try:
            await update.message.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="❌ Passing cookies as command arguments is not supported (they would stay in the chat). "
                 "Upload cookies.txt as a file and reply to it with /setcookie."
        )
        return

    else:
        await update.message.reply_text(
            "📝 Cookie Update Command\n\n"
            "1. Upload your cookies.txt file (Netscape format)\n"
            "2. Reply to the file with /setcookie\n"
            "3. Delete the file from the chat afterwards\n\n"
            "Expected format:\n"
            "# Netscape HTTP Cookie File\n"
            ".youtube.com<TAB>TRUE<TAB>/<TAB>..."
        )
        return

    ok, info = validate_cookie_content(cookie_content)
    if not ok:
        await update.message.reply_text(f"❌ Invalid cookies.\n\n{info}")
        return

    try:
        write_cookies_atomically(cookie_content)
        logger.info(f"Admin {user_id} updated cookies.txt from {source} ({info})")
        await update.message.reply_text(
            f"✅ Cookies updated successfully.\n📄 {info}\n\n"
            "🔒 Please delete the cookies file from this chat."
        )
    except Exception as e:
        logger.error(f"Failed to update cookies: {e}")
        await update.message.reply_text(f"❌ Failed to save cookies:\n{str(e)[:200]}")


async def getcookie_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    if not is_admin(user_id):
        await update.message.reply_text(
            "⛔ Access Denied\n\n"
            "This command is only available to the bot administrator."
        )
        return

    if not COOKIES_PATH.exists():
        await update.message.reply_text(
            "❌ No cookies.txt file found!\n\n"
            "Use /setcookie to upload cookies."
        )
        return

    with open(COOKIES_PATH, 'rb') as f:
        await update.message.reply_document(document=f, filename="cookies.txt")


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    document = update.message.document

    if not document:
        return
    if not is_admin(user_id):
        return

    if document.file_name and document.file_name.lower().endswith('.txt'):
        await update.message.reply_text(
            "📄 Cookie file received!\n\n"
            "Reply to this file with /setcookie to update cookies.txt."
        )


# ==================== Messages & downloads ====================

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip()

    if await playlist_handler.process_range_input(update, context):
        return

    if is_youtube_url(text):
        if is_playlist_url(text):
            await playlist_handler.handle_playlist_url(update, context, text)
        else:
            await handle_video_url(update, context, text)
    else:
        await search_handler.search_videos(update, context, text)


async def handle_video_url(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    user_id = update.effective_user.id

    if is_download_active(user_id):
        await update.message.reply_text(
            "⏳ You already have an active download!\n\n"
            "Use /cancel to stop it first."
        )
        return

    settings = await db.get_user_settings(user_id)

    if settings['download_mode'] == 'fixed':
        await start_video_download(update, context, url, settings['default_quality'])
    else:
        context.user_data['pending_video_url'] = url

        keyboard = [
            [
                InlineKeyboardButton("360p", callback_data="vq_360p"),
                InlineKeyboardButton("480p", callback_data="vq_480p"),
            ],
            [
                InlineKeyboardButton("720p", callback_data="vq_720p"),
                InlineKeyboardButton("1080p", callback_data="vq_1080p"),
            ],
            [
                InlineKeyboardButton("🔝 Best", callback_data="vq_best"),
                InlineKeyboardButton("🎵 Audio", callback_data="vq_audio"),
            ],
            [
                InlineKeyboardButton("🖼️ Thumbnail", callback_data="vq_thumb"),
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="vq_cancel")],
        ]

        await update.message.reply_text(
            "🎬 Select Download Option:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


async def start_video_download(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    quality: str,
    is_callback: bool = False
) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if quality not in VALID_VIDEO_OPTIONS:
        quality = "720p"

    downloader = YouTubeDownloader(user_id)

    try:
        async with download_session(user_id, "video", downloader):
            await _run_single_download(update, context, downloader, url, quality, is_callback)
    except AlreadyActive:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⏳ You already have an active download!\n\nUse /cancel to stop it first."
        )


async def _run_single_download(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    downloader: YouTubeDownloader,
    url: str,
    quality: str,
    is_callback: bool,
) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    set_shared_cancel_flag(context, user_id, False)

    settings = await db.get_user_settings(user_id)
    cleanup_delay = settings.get('cleanup_timer', 600)

    cancel_keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 Cancel Download", callback_data="cancel_download")]
    ])

    if is_callback:
        progress_msg = await update.callback_query.edit_message_text(
            "📥 Preparing download...",
            reply_markup=cancel_keyboard
        )
    else:
        progress_msg = await update.message.reply_text(
            "📥 Preparing download...",
            reply_markup=cancel_keyboard
        )

    kind = {"audio": "audio", "thumb": "thumb"}.get(quality, "video")
    metadata = None

    try:
        if kind == "audio":
            metadata = await downloader.download_audio_with_metadata(url)
        elif kind == "thumb":
            metadata = await downloader.download_thumbnail(url)
        else:
            metadata = await downloader.download_video_with_metadata(url, quality)

        files = result_files(metadata)

        if downloader.cancelled or get_shared_cancel_flag(context, user_id):
            for path in files:
                if path and path.exists():
                    await cleanup_file(path)
            return

        path = primary_file(metadata, kind)
        if not (metadata and path and path.exists()):
            await progress_msg.edit_text("❌ Download failed: no file was produced.")
            return

        await send_result(context.bot, chat_id, metadata, kind, caption=truncate_text(metadata.title, 60))

        try:
            await db.add_to_history({
                'user_id': user_id,
                'video_id': metadata.video_id,
                'video_title': metadata.title,
                'video_url': url,
                'file_type': kind,
                'quality': quality,
                'file_size': metadata.filesize,
            })
        except Exception as hist_err:
            logger.warning(f"Could not record history: {hist_err}")

        schedule_cleanup(files, cleanup_delay)

        try:
            await progress_msg.delete()
        except Exception:
            pass

    except Exception as e:
        for path in result_files(metadata):
            if path and path.exists() and not downloader.cancelled:
                schedule_cleanup([path], 0)
        try:
            await progress_msg.edit_text(get_error_message(e))
        except Exception:
            pass
        logger.error(f"Download failed for {url}: {e}")


# ==================== Callbacks ====================

async def _busy_alert(query) -> None:
    await query.answer("⏳ You already have an active download. Use /cancel first.", show_alert=True)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data
    user_id = update.effective_user.id

    if data == "cancel_download":
        await query.answer("🛑 Stopping...")
        logger.info(f"Cancel button pressed by user {user_id}")

        await _cancel_everything(context, user_id)

        try:
            await query.edit_message_text(
                "🛑 Download Stopped!\n\n"
                "Temp files cleaned. Send a new link to start again."
            )
        except Exception:
            pass
        return

    if data in ("settings_open", "settings_back"):
        await query.answer()
        await settings_handler.show_settings(update, context)
    elif data == "settings_quality":
        await settings_handler.show_quality_options(update, context)
    elif data == "settings_mode":
        await settings_handler.show_mode_options(update, context)
    elif data == "settings_cleanup":
        await settings_handler.show_cleanup_options(update, context)
    elif data.startswith("setq_"):
        await settings_handler.update_quality(update, context, data.removeprefix("setq_"))
    elif data.startswith("setm_"):
        await settings_handler.update_mode(update, context, data.removeprefix("setm_"))
    elif data.startswith("setc_"):
        try:
            seconds = int(data.removeprefix("setc_"))
        except ValueError:
            await query.answer("Invalid option", show_alert=True)
            return
        await settings_handler.update_cleanup(update, context, seconds)
    elif data == "settings_close":
        await query.answer()
        await query.delete_message()
    elif data == "help":
        await help_command(update, context)
    elif data == "pl_all":
        await playlist_handler.handle_download_all(update, context)
    elif data == "pl_range":
        await playlist_handler.handle_range_selection(update, context)
    elif data == "pl_cancel":
        # Only closes the selection menu: it must not touch a download that is already running.
        await query.answer("Cancelled")
        await query.edit_message_text("❌ Playlist cancelled.")
        context.user_data.pop('pending_playlist', None)
        context.user_data.pop('awaiting_range', None)
    elif data.startswith("plq_"):
        quality = data.removeprefix("plq_")
        if quality not in PLAYLIST_QUALITIES:
            await query.answer("Unknown option", show_alert=True)
            return
        try:
            async with download_session(user_id, "playlist"):
                await playlist_handler.start_playlist_download(update, context, quality)
        except AlreadyActive:
            await _busy_alert(query)
    elif data.startswith("vq_"):
        quality = data.removeprefix("vq_")

        if quality == "cancel":
            context.user_data.pop('pending_video_url', None)
            await query.answer("Cancelled")
            await query.edit_message_text("❌ Cancelled.")
            return

        if quality not in VALID_VIDEO_OPTIONS:
            await query.answer("Unknown option", show_alert=True)
            return

        if is_download_active(user_id):
            await _busy_alert(query)
            return

        url = context.user_data.pop('pending_video_url', None)
        if url:
            await query.answer()
            await start_video_download(update, context, url, quality, is_callback=True)
        else:
            await query.answer("Session expired")
            await query.edit_message_text("❌ Session expired. Send URL again.")
    elif data.startswith("sr_"):
        if data == "sr_cancel":
            await query.answer("Cancelled")
            await query.edit_message_text("❌ Search cancelled.")
            context.user_data.pop('search_results', None)
            return

        parts = data.split("_")
        if len(parts) != 3 or parts[1] not in ("v", "a") or not parts[2].isdigit():
            await query.answer("Unknown action", show_alert=True)
            return

        if is_download_active(user_id):
            await _busy_alert(query)
            return

        is_audio = parts[1] == "a"
        index = int(parts[2])

        url = await search_handler.handle_search_selection(update, context, index, is_audio)
        if url:
            quality = "audio" if is_audio else "720p"
            await start_video_download(update, context, url, quality, is_callback=True)
    else:
        await query.answer("Unknown action")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error(f"Exception: {context.error}", exc_info=context.error)


# ==================== Lifecycle ====================

async def post_init(application: Application) -> None:
    global db, playlist_handler, settings_handler, search_handler

    db = await init_database()
    playlist_handler = PlaylistHandler(db)
    settings_handler = SettingsHandler(db)
    search_handler = SearchHandler()

    purged = await db.purge_finished_tasks(7)
    removed = await asyncio.to_thread(sweep_old_files, STALE_FILE_MAX_AGE)
    logger.info(f"Startup cleanup: {purged} old task rows, {removed} stale files removed")

    logger.info("Bot initialized successfully")

    if RESUME_ENABLED:
        await playlist_handler.resume_tasks(application)
    else:
        for task in await db.get_pending_tasks():
            await db.update_task(task['task_id'], {'status': 'failed'})


async def post_shutdown(application: Application) -> None:
    if playlist_handler is not None:
        # Interrupted playlists stay 'in_progress' in the DB and are resumed on the next start.
        playlist_handler.shutting_down = True

    for user_id in list(active_downloads.keys()):
        cancel_download(user_id)

    await close_database()
    logger.info("Bot shutdown complete")


def build_application() -> Application:
    builder = (
        Application.builder()
        .token(BOT_TOKEN)
        # Without this, updates are handled one at a time and /cancel cannot run during a download.
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
    )
    if BOT_API_BASE_URL:
        builder = (
            builder
            .base_url(f"{BOT_API_BASE_URL}/bot")
            .base_file_url(f"{BOT_API_BASE_URL}/file/bot")
            .local_mode(BOT_API_LOCAL_MODE)
        )
    application = builder.build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("cleanup", cleanup_command))
    application.add_handler(CommandHandler("setcookie", setcookie_command))
    application.add_handler(CommandHandler("getcookie", getcookie_command))

    application.add_handler(MessageHandler(
        filters.Document.FileExtension("txt"),
        handle_document
    ))
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        handle_message
    ))

    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    application = build_application()
    logger.info("Starting bot...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
