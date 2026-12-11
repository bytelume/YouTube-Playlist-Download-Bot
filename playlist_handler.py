"""
Playlist handling module with resume support and progress tracking.
Native Telegram Video/Audio support with thumbnails.
"""

import asyncio
import logging
from pathlib import Path
from typing import Optional, Dict, Any, List, Set

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import FLOOD_DELAY, MAX_PLAYLIST_SIZE
from database import Database
from downloader import YouTubeDownloader, FileTooLarge, get_error_message, cancel_download
from media import send_result, primary_file, result_files
from utils import (
    generate_task_id, parse_range_string, create_progress_bar,
    truncate_text, cleanup_file, schedule_cleanup, esc,
)

logger = logging.getLogger(__name__)

PLAYLIST_QUALITIES = ("360p", "480p", "720p", "1080p", "audio")


class PlaylistHandler:
    def __init__(self, db: Database):
        self.db = db
        # task_id -> True when cancellation was requested (previously confusingly named active_downloads)
        self._cancel_requested: Dict[str, bool] = {}
        # task_id -> user_id for every task currently running in this process
        self._task_users: Dict[str, int] = {}
        self.shutting_down = False

    # ---------- state helpers ----------

    def has_active_task(self, user_id: int) -> bool:
        return user_id in self._task_users.values()

    def _register(self, task_id: str, user_id: int) -> None:
        self._cancel_requested[task_id] = False
        self._task_users[task_id] = user_id

    def _unregister(self, task_id: str) -> None:
        self._cancel_requested.pop(task_id, None)
        self._task_users.pop(task_id, None)

    def _is_cancelled(self, application, task_id: str, user_id: int) -> bool:
        if self._cancel_requested.get(task_id):
            return True
        try:
            return bool(application.user_data.get(user_id, {}).get('cancelled'))
        except Exception:
            return False

    def _cancel_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🛑 Cancel Download", callback_data="cancel_download")]
        ])

    async def _cleanup_cancelled_media(self, filepaths: List[Optional[Path]]) -> None:
        for filepath in filepaths:
            try:
                if filepath and filepath.exists():
                    await cleanup_file(filepath)
            except Exception:
                pass

    async def _edit(self, bot, chat_id: int, message_id: int, text: str, markup=None) -> None:
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except BadRequest:
            pass
        except Exception as e:
            logger.debug(f"Could not edit progress message: {e}")

    # ---------- UI flow ----------

    async def handle_playlist_url(self, update: Update, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
        user_id = update.effective_user.id

        context.user_data['cancelled'] = False
        context.application.user_data[user_id]['cancelled'] = False

        status_msg = await update.message.reply_text("🔍 Analyzing playlist...")

        try:
            downloader = YouTubeDownloader(user_id)
            playlist_info = await downloader.get_playlist_info(url)

            if not playlist_info:
                await status_msg.edit_text("❌ Failed to fetch playlist info.")
                return

            entries = playlist_info.get('entries', [])
            total_videos = len(entries)

            if total_videos == 0:
                await status_msg.edit_text("❌ Playlist is empty or unavailable.")
                return

            title = playlist_info.get('title', 'Unknown Playlist')
            context.user_data['pending_playlist'] = {
                'url': url,
                'title': title,
                'entries': entries[:MAX_PLAYLIST_SIZE],
                'total': min(total_videos, MAX_PLAYLIST_SIZE),
            }

            keyboard = [
                [
                    InlineKeyboardButton("📥 Download All", callback_data="pl_all"),
                    InlineKeyboardButton("📝 Select Range", callback_data="pl_range"),
                ],
                [InlineKeyboardButton("❌ Cancel", callback_data="pl_cancel")]
            ]

            count_line = f"{total_videos}"
            if total_videos > MAX_PLAYLIST_SIZE:
                count_line += f" (first {MAX_PLAYLIST_SIZE} will be available)"

            info_text = (
                "📂 <b>Playlist Found!</b>\n\n"
                f"📋 <b>Title:</b> {esc(truncate_text(title, 50))}\n"
                f"📊 <b>Videos:</b> {esc(count_line)}\n"
                f"👤 <b>Uploader:</b> {esc(playlist_info.get('uploader', 'Unknown'))}\n\n"
                "What would you like to do?"
            )

            await status_msg.edit_text(
                info_text,
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode=ParseMode.HTML
            )

        except Exception as e:
            logger.error(f"Playlist analysis failed: {e}")
            await status_msg.edit_text(f"❌ Failed to analyze playlist: {esc(str(e)[:100])}", parse_mode=ParseMode.HTML)

    async def handle_download_all(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()

        playlist_data = context.user_data.get('pending_playlist')
        if not playlist_data:
            await query.edit_message_text("❌ Session expired. Please send the playlist link again.")
            return

        indices = set(range(1, playlist_data['total'] + 1))
        await self._show_quality_selection(query, context, indices)

    async def handle_range_selection(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()

        playlist_data = context.user_data.get('pending_playlist')
        if not playlist_data:
            await query.edit_message_text("❌ Session expired. Please send the playlist link again.")
            return

        context.user_data['awaiting_range'] = True

        entries = playlist_data['entries'][:20]
        video_list = "\n".join([
            f"{i+1}. {truncate_text(entry.get('title') or 'Unknown', 40)}"
            for i, entry in enumerate(entries)
        ])

        if playlist_data['total'] > 20:
            video_list += f"\n... and {playlist_data['total'] - 20} more"

        await query.edit_message_text(
            "📝 <b>Select Videos to Download</b>\n\n"
            f"<pre>{esc(video_list)}</pre>\n\n"
            "Enter your selection:\n"
            "• Single videos: <code>1, 5, 10</code>\n"
            "• Ranges: <code>1-10, 15-20</code>\n"
            "• Combined: <code>1-5, 8, 12-15</code>\n"
            "• All videos: <code>all</code>\n\n"
            "Type your selection and send:",
            parse_mode=ParseMode.HTML
        )

    def _quality_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("360p", callback_data="plq_360p"),
                InlineKeyboardButton("480p", callback_data="plq_480p"),
            ],
            [
                InlineKeyboardButton("720p", callback_data="plq_720p"),
                InlineKeyboardButton("1080p", callback_data="plq_1080p"),
            ],
            [InlineKeyboardButton("🎵 Audio Only", callback_data="plq_audio")],
            [InlineKeyboardButton("❌ Cancel", callback_data="pl_cancel")]
        ])

    async def process_range_input(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
        if not context.user_data.get('awaiting_range'):
            return False

        playlist_data = context.user_data.get('pending_playlist')
        if not playlist_data:
            await update.message.reply_text("❌ Session expired. Please send the playlist link again.")
            context.user_data['awaiting_range'] = False
            return True

        range_str = update.message.text.strip()
        indices, error = parse_range_string(range_str, playlist_data['total'])

        if error:
            await update.message.reply_text(
                f"❌ {error}\n\nPlease enter a valid range (1-{playlist_data['total']}):"
            )
            return True

        if not indices:
            await update.message.reply_text("❌ No valid videos selected. Please try again:")
            return True

        context.user_data['awaiting_range'] = False
        context.user_data['selected_indices'] = indices

        await update.message.reply_text(
            f"✅ Selected {len(indices)} videos.\n\nChoose download quality:",
            reply_markup=self._quality_keyboard()
        )

        return True

    async def _show_quality_selection(self, query, context: ContextTypes.DEFAULT_TYPE, indices: Set[int]) -> None:
        context.user_data['selected_indices'] = indices

        await query.edit_message_text(
            f"✅ <b>{len(indices)} videos selected</b>\n\nChoose download quality:",
            reply_markup=self._quality_keyboard(),
            parse_mode=ParseMode.HTML
        )

    # ---------- download ----------

    async def start_playlist_download(self, update: Update, context: ContextTypes.DEFAULT_TYPE, quality: str) -> None:
        query = update.callback_query
        await query.answer()

        user_id = update.effective_user.id
        chat_id = update.effective_chat.id

        if quality not in PLAYLIST_QUALITIES:
            await query.edit_message_text("❌ Unknown quality option.")
            return

        context.user_data['cancelled'] = False
        context.application.user_data[user_id]['cancelled'] = False

        playlist_data = context.user_data.get('pending_playlist')
        selected_indices = context.user_data.get('selected_indices', set())

        if not playlist_data or not selected_indices:
            await query.edit_message_text("❌ Session expired. Please try again.")
            return

        task_id = generate_task_id(user_id, playlist_data['url'])
        self._register(task_id, user_id)

        try:
            progress_msg = await query.edit_message_text(
                "📥 <b>Starting Playlist Download</b>\n\n"
                f"📂 {esc(truncate_text(playlist_data['title'], 40))}\n"
                f"📊 0/{len(selected_indices)} videos\n"
                "[░░░░░░░░░░] 0%\n\n"
                "⏳ Preparing...",
                parse_mode=ParseMode.HTML,
                reply_markup=self._cancel_markup()
            )

            await self.db.create_task({
                'task_id': task_id,
                'user_id': user_id,
                'chat_id': chat_id,
                'message_id': progress_msg.message_id,
                'task_type': 'playlist',
                'playlist_url': playlist_data['url'],
                'playlist_title': playlist_data['title'],
                'total_videos': len(selected_indices),
                'current_index': 0,
                'selected_indices': sorted(selected_indices),
                'quality': quality,
                'status': 'in_progress',
            })

            context.user_data.pop('pending_playlist', None)
            context.user_data.pop('selected_indices', None)

            await self._execute_playlist_download(
                task_id=task_id,
                user_id=user_id,
                playlist_data=playlist_data,
                indices=sorted(selected_indices),
                quality=quality,
                chat_id=chat_id,
                progress_msg_id=progress_msg.message_id,
                bot=context.bot,
                application=context.application,
            )
        finally:
            self._unregister(task_id)

    async def _mark_cancelled(self, task_id: str, bot, chat_id: int, msg_id: int) -> None:
        await self.db.update_task(task_id, {'status': 'cancelled'})
        await self._edit(bot, chat_id, msg_id, "❌ Download cancelled by user.")

    async def _execute_playlist_download(
        self,
        task_id: str,
        user_id: int,
        playlist_data: Dict[str, Any],
        indices: List[int],
        quality: str,
        chat_id: int,
        progress_msg_id: int,
        bot,
        application,
        start_offset: int = 0,
    ) -> None:
        entries = playlist_data['entries']
        total = len(indices)
        successful = 0
        failed = 0
        too_large = 0
        kind = "audio" if quality == "audio" else "video"

        user_settings = await self.db.get_user_settings(user_id)
        cleanup_delay = user_settings.get('cleanup_timer', 600)

        downloader = YouTubeDownloader(user_id)
        title_html = esc(truncate_text(playlist_data['title'], 40))

        for i in range(start_offset + 1, total + 1):
            idx = indices[i - 1]

            if self.shutting_down:
                return  # keep the task 'in_progress' so it is resumed after restart

            if self._is_cancelled(application, task_id, user_id):
                downloader.cancelled = True
                cancel_download(user_id)
                await self._mark_cancelled(task_id, bot, chat_id, progress_msg_id)
                return

            if idx - 1 >= len(entries):
                failed += 1
                await self.db.update_task(task_id, {'current_index': i})
                continue

            entry = entries[idx - 1]
            video_title = truncate_text(entry.get('title') or f'Video {idx}', 35)
            video_url = entry.get('url') or f"https://www.youtube.com/watch?v={entry.get('id')}"

            progress_bar = create_progress_bar(i - 1, total, 10)
            progress_pct = int(((i - 1) / total) * 100)

            await self._edit(
                bot, chat_id, progress_msg_id,
                "📥 <b>Downloading Playlist</b>\n\n"
                f"📂 {title_html}\n"
                f"📊 {i-1}/{total} completed\n"
                f"[{progress_bar}] {progress_pct}%\n\n"
                "⬇️ <b>Now downloading:</b>\n"
                f"🎬 {esc(video_title)}\n"
                "⏳ Starting...",
                self._cancel_markup(),
            )

            metadata = None
            try:
                if kind == "audio":
                    metadata = await downloader.download_audio_with_metadata(video_url)
                else:
                    metadata = await downloader.download_video_with_metadata(video_url, quality)

                if self.shutting_down:
                    return

                if self._is_cancelled(application, task_id, user_id):
                    downloader.cancelled = True
                    cancel_download(user_id)
                    await self._cleanup_cancelled_media(result_files(metadata))
                    await self._mark_cancelled(task_id, bot, chat_id, progress_msg_id)
                    return

                path = primary_file(metadata, kind)
                if metadata and path and path.exists():
                    await send_result(
                        bot, chat_id, metadata, kind,
                        caption=f"🎬 {video_title}\n📊 [{i}/{total}]",
                    )
                    successful += 1

                    try:
                        await self.db.add_to_history({
                            'user_id': user_id,
                            'video_id': metadata.video_id,
                            'video_title': metadata.title,
                            'video_url': video_url,
                            'file_type': kind,
                            'quality': quality,
                            'file_size': metadata.filesize,
                        })
                    except Exception as hist_err:
                        logger.warning(f"Could not record history: {hist_err}")

                    schedule_cleanup(result_files(metadata), cleanup_delay)
                else:
                    failed += 1

            except FileTooLarge as e:
                failed += 1
                too_large += 1
                logger.warning(f"Skipped {video_url}: {e}")
            except Exception as e:
                if self.shutting_down:
                    return
                if self._is_cancelled(application, task_id, user_id):
                    downloader.cancelled = True
                    cancel_download(user_id)
                    await self._mark_cancelled(task_id, bot, chat_id, progress_msg_id)
                    return

                failed += 1
                logger.error(f"Failed to download {video_url}: {get_error_message(e)} ({e})")
                await self._cleanup_cancelled_media(result_files(metadata))

            await self.db.update_task(task_id, {'current_index': i})
            await asyncio.sleep(FLOOD_DELAY)

        summary = (
            "✅ <b>Playlist Download Complete!</b>\n\n"
            f"📂 {title_html}\n"
            f"✅ Successful: {successful}\n"
            f"❌ Failed: {failed}\n"
        )
        if too_large:
            summary += f"📦 Too large for Telegram: {too_large}\n"
        if start_offset:
            summary += f"🔄 (counts since restart; {start_offset} were handled before)\n"
        summary += f"📊 Total: {total}"

        await self._edit(bot, chat_id, progress_msg_id, summary)
        await self.db.complete_task(task_id)

    async def cancel_download(self, task_id: str) -> bool:
        """Request cancellation. Returns True if the task is running in this process."""
        if task_id in self._cancel_requested:
            self._cancel_requested[task_id] = True
            task = await self.db.get_task(task_id)
            if task:
                try:
                    cancel_download(task['user_id'])
                except Exception:
                    pass
            return True

        # A stale row from a previous run: mark it cancelled so it is never resumed.
        await self.db.update_task(task_id, {'status': 'cancelled'})
        return False

    # ---------- resume ----------

    async def resume_tasks(self, application) -> None:
        """Resume playlist tasks that were interrupted by a restart (runs them in the background)."""
        pending_tasks = await self.db.get_pending_tasks()
        for task in pending_tasks:
            if task['task_type'] != 'playlist' or task['status'] != 'in_progress':
                continue
            # Register synchronously so a new download can't start for this user in the meantime.
            self._register(task['task_id'], task['user_id'])
            application.create_task(self._resume_one(application, task), name=f"resume_{task['task_id']}")

    async def _resume_one(self, application, task: Dict[str, Any]) -> None:
        task_id, user_id, chat_id = task['task_id'], task['user_id'], task['chat_id']
        bot = application.bot
        try:
            indices = sorted(task['selected_indices'])
            start = int(task.get('current_index') or 0)

            if not indices or start >= len(indices):
                await self.db.complete_task(task_id)
                return

            info = await YouTubeDownloader(user_id).get_playlist_info(task['playlist_url'])
            entries = (info or {}).get('entries', [])[:MAX_PLAYLIST_SIZE]
            if not entries:
                await self.db.update_task(task_id, {'status': 'failed'})
                await self._notify(bot, chat_id, "❌ The bot restarted and could not resume your playlist download. Please send the link again.")
                return

            await self._notify(bot, chat_id, f"🔄 Bot restarted - resuming playlist from video {start + 1}/{len(indices)}.")

            playlist_data = {
                'url': task['playlist_url'],
                'title': task.get('playlist_title') or (info or {}).get('title', 'Playlist'),
                'entries': entries,
            }
            await self._execute_playlist_download(
                task_id=task_id,
                user_id=user_id,
                playlist_data=playlist_data,
                indices=indices,
                quality=task.get('quality') or '720p',
                chat_id=chat_id,
                progress_msg_id=task.get('message_id') or 0,
                bot=bot,
                application=application,
                start_offset=start,
            )
        except Exception as e:
            logger.error(f"Resume of task {task_id} failed: {e}")
            if not self.shutting_down:
                with_status = {'status': 'failed'}
                try:
                    await self.db.update_task(task_id, with_status)
                except Exception:
                    pass
        finally:
            self._unregister(task_id)

    async def _notify(self, bot, chat_id: int, text: str) -> None:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:
            logger.debug(f"Could not notify chat {chat_id}: {e}")
