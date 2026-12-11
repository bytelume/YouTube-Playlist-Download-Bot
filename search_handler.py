"""
Search handler for YouTube video search (HTML parse mode, titles are escaped).
"""

import logging

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from downloader import YouTubeDownloader
from utils import format_duration, truncate_text, esc

logger = logging.getLogger(__name__)

MAX_QUERY_LENGTH = 200


class SearchHandler:
    """Handle YouTube search functionality."""

    async def search_videos(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        query: str
    ) -> None:
        """Search for videos and display results."""
        user_id = update.effective_user.id
        query = " ".join(query.split())

        if len(query) > MAX_QUERY_LENGTH:
            await update.message.reply_text("❌ Search query is too long.")
            return

        status_msg = await update.message.reply_text(
            f"🔍 Searching for: <b>{esc(query)}</b>...",
            parse_mode=ParseMode.HTML
        )

        try:
            downloader = YouTubeDownloader(user_id)
            results = await downloader.search_videos(query, max_results=5)

            if not results:
                await status_msg.edit_text("❌ No results found.")
                return

            context.user_data['search_results'] = results

            text = "🔍 <b>Search Results:</b>\n\n"
            keyboard = []

            for i, video in enumerate(results, 1):
                duration = format_duration(video.get('duration', 0)) if video.get('duration') else 'N/A'
                uploader = truncate_text(video.get('uploader', 'Unknown'), 20)
                title = truncate_text(video.get('title', 'Unknown'), 45)

                text += f"<b>{i}.</b> {esc(title)}\n"
                text += f"   👤 {esc(uploader)} | ⏱️ {esc(duration)}\n\n"

                keyboard.append([
                    InlineKeyboardButton(f"📹 {i}. Video", callback_data=f"sr_v_{i-1}"),
                    InlineKeyboardButton(f"🎵 {i}. Audio", callback_data=f"sr_a_{i-1}"),
                ])

            keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="sr_cancel")])

            await status_msg.edit_text(
                text,
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode=ParseMode.HTML
            )

        except Exception as e:
            logger.error(f"Search failed for {query!r}: {e}")
            await status_msg.edit_text(f"❌ Search failed: {esc(str(e)[:100])}", parse_mode=ParseMode.HTML)

    async def handle_search_selection(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        index: int,
        is_audio: bool
    ) -> str:
        """Handle search result selection. Returns video URL."""
        query = update.callback_query
        await query.answer()

        results = context.user_data.get('search_results', [])

        if index < 0 or index >= len(results):
            await query.edit_message_text("❌ Invalid selection or session expired. Search again.")
            return ""

        video = results[index]
        url = video.get('url', '')

        context.user_data.pop('search_results', None)

        await query.edit_message_text(
            f"✅ Selected: <b>{esc(truncate_text(video.get('title', 'Unknown'), 50))}</b>\n\n"
            f"{'🎵' if is_audio else '📹'} Preparing download...",
            parse_mode=ParseMode.HTML
        )

        return url
