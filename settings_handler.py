"""
User settings handler with inline keyboard interface (HTML parse mode).
"""

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from database import Database
from config import QUALITY_OPTIONS, CLEANUP_OPTIONS, DOWNLOAD_MODES
from utils import esc


class SettingsHandler:
    """Handle user settings with inline keyboards."""

    def __init__(self, db: Database):
        self.db = db

    async def _edit(self, query, text: str, keyboard) -> None:
        try:
            await query.edit_message_text(
                text,
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode=ParseMode.HTML,
            )
        except BadRequest as e:
            # Re-selecting the current value produces an identical message: not an error.
            if "not modified" not in str(e).lower():
                raise

    async def show_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show main settings menu."""
        user_id = update.effective_user.id
        settings = await self.db.get_user_settings(user_id)

        keyboard = [
            [InlineKeyboardButton(
                f"🎬 Quality: {settings['default_quality']}",
                callback_data="settings_quality"
            )],
            [InlineKeyboardButton(
                f"📥 Mode: {settings['download_mode'].title()}",
                callback_data="settings_mode"
            )],
            [InlineKeyboardButton(
                f"🧹 Cleanup: {self._format_cleanup(settings['cleanup_timer'])}",
                callback_data="settings_cleanup"
            )],
            [InlineKeyboardButton("❌ Close", callback_data="settings_close")],
        ]

        text = (
            "⚙️ <b>Settings</b>\n\n"
            f"🎬 <b>Default Quality:</b> {esc(settings['default_quality'])}\n"
            f"📥 <b>Download Mode:</b> {esc(settings['download_mode'].title())}\n"
            f"🧹 <b>Cleanup Timer:</b> {esc(self._format_cleanup(settings['cleanup_timer']))}\n\n"
            "Tap a button to change settings."
        )

        if update.callback_query:
            await self._edit(update.callback_query, text, keyboard)
        else:
            await update.message.reply_text(
                text,
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode=ParseMode.HTML
            )

    async def show_quality_options(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show quality selection options."""
        query = update.callback_query
        await query.answer()

        user_id = update.effective_user.id
        settings = await self.db.get_user_settings(user_id)
        current = settings['default_quality']

        keyboard = []
        row = []
        for quality in QUALITY_OPTIONS.keys():
            marker = "✅ " if quality == current else ""
            row.append(InlineKeyboardButton(
                f"{marker}{quality}",
                callback_data=f"setq_{quality}"
            ))
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)

        keyboard.append([InlineKeyboardButton("⬅️ Back", callback_data="settings_back")])

        await self._edit(
            query,
            "🎬 <b>Select Default Quality</b>\n\n"
            "This quality will be used when 'Fixed' mode is enabled.",
            keyboard,
        )

    async def show_mode_options(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show download mode options."""
        query = update.callback_query
        await query.answer()

        user_id = update.effective_user.id
        settings = await self.db.get_user_settings(user_id)
        current = settings['download_mode']

        keyboard = []
        for mode in DOWNLOAD_MODES:
            marker = "✅ " if mode == current else ""
            keyboard.append([InlineKeyboardButton(
                f"{marker}{mode.title()} Selection",
                callback_data=f"setm_{mode}"
            )])

        keyboard.append([InlineKeyboardButton("⬅️ Back", callback_data="settings_back")])

        await self._edit(
            query,
            "📥 <b>Select Download Mode</b>\n\n"
            "• <b>Fixed:</b> Uses default quality automatically\n"
            "• <b>Manual:</b> Shows quality buttons for each download",
            keyboard,
        )

    async def show_cleanup_options(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show cleanup timer options."""
        query = update.callback_query
        await query.answer()

        user_id = update.effective_user.id
        settings = await self.db.get_user_settings(user_id)
        current = settings['cleanup_timer']

        keyboard = []
        for label, seconds in CLEANUP_OPTIONS.items():
            marker = "✅ " if seconds == current else ""
            keyboard.append([InlineKeyboardButton(
                f"{marker}{label.upper()}",
                callback_data=f"setc_{seconds}"
            )])

        keyboard.append([InlineKeyboardButton("⬅️ Back", callback_data="settings_back")])

        await self._edit(
            query,
            "🧹 <b>Cleanup Timer</b>\n\n"
            "Files are deleted from server after this time.\n"
            "Choose 'Never' to keep files until manual cleanup.",
            keyboard,
        )

    async def update_quality(self, update: Update, context: ContextTypes.DEFAULT_TYPE, quality: str) -> None:
        """Update user's default quality."""
        query = update.callback_query
        if quality not in QUALITY_OPTIONS:
            await query.answer("Invalid quality", show_alert=True)
            return
        await query.answer(f"Quality set to {quality}")

        user_id = update.effective_user.id
        await self.db.update_user_setting(user_id, "default_quality", quality)
        await self.show_settings(update, context)

    async def update_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str) -> None:
        """Update user's download mode."""
        query = update.callback_query
        if mode not in DOWNLOAD_MODES:
            await query.answer("Invalid mode", show_alert=True)
            return
        await query.answer(f"Mode set to {mode}")

        user_id = update.effective_user.id
        await self.db.update_user_setting(user_id, "download_mode", mode)
        await self.show_settings(update, context)

    async def update_cleanup(self, update: Update, context: ContextTypes.DEFAULT_TYPE, seconds: int) -> None:
        """Update user's cleanup timer."""
        query = update.callback_query
        if seconds not in CLEANUP_OPTIONS.values():
            await query.answer("Invalid option", show_alert=True)
            return
        await query.answer("Cleanup timer updated")

        user_id = update.effective_user.id
        await self.db.update_user_setting(user_id, "cleanup_timer", seconds)
        await self.show_settings(update, context)

    def _format_cleanup(self, seconds: int) -> str:
        """Format cleanup timer for display."""
        if seconds == -1:
            return "Never"
        elif seconds < 60:
            return f"{seconds}s"
        else:
            return f"{seconds // 60}m"
