"""
Database module for persistent storage using aiosqlite.
Handles user settings, active tasks, and download history.
"""

import aiosqlite
import json
import asyncio
from typing import Optional, Dict, List, Any
import logging

from config import DATABASE_PATH, SCHEMA_PATH

logger = logging.getLogger(__name__)

# Column whitelists: column names are interpolated into SQL, so never trust the caller.
USER_SETTING_COLUMNS = {"default_quality", "download_mode", "cleanup_timer"}
TASK_COLUMNS = {
    "chat_id", "message_id", "playlist_title", "total_videos", "current_index",
    "selected_indices", "quality", "status",
}
FINISHED_STATUSES = ("completed", "cancelled", "failed")


class Database:
    """Async SQLite database handler."""

    _instance: Optional['Database'] = None
    _lock = asyncio.Lock()

    def __init__(self):
        self.db_path = DATABASE_PATH
        self.connection: Optional[aiosqlite.Connection] = None

    @classmethod
    async def get_instance(cls) -> 'Database':
        """Get singleton database instance."""
        async with cls._lock:
            if cls._instance is None:
                instance = Database()
                await instance.initialize()
                cls._instance = instance
            return cls._instance

    async def initialize(self) -> None:
        """Initialize database connection and create tables."""
        self.connection = await aiosqlite.connect(self.db_path)
        self.connection.row_factory = aiosqlite.Row

        # Better concurrency for a bot that writes from several handlers.
        await self.connection.execute("PRAGMA journal_mode=WAL")
        await self.connection.execute("PRAGMA busy_timeout=5000")

        if SCHEMA_PATH.exists():
            with open(SCHEMA_PATH, 'r', encoding='utf-8') as f:
                schema = f.read()
            await self.connection.executescript(schema)
            await self.connection.commit()

        logger.info("Database initialized successfully")

    async def close(self) -> None:
        """Close database connection."""
        if self.connection:
            await self.connection.close()
            self.connection = None
            logger.info("Database connection closed")

    # ==================== User Settings ====================

    async def _select_settings(self, user_id: int) -> Optional[Dict[str, Any]]:
        async with self.connection.execute(
            "SELECT * FROM user_settings WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_user_settings(self, user_id: int) -> Dict[str, Any]:
        """Get user settings, creating default if not exists (race-safe)."""
        settings = await self._select_settings(user_id)
        if settings:
            return settings

        await self.connection.execute(
            """INSERT OR IGNORE INTO user_settings (user_id, default_quality, download_mode, cleanup_timer)
               VALUES (?, '720p', 'manual', 600)""",
            (user_id,)
        )
        await self.connection.commit()

        settings = await self._select_settings(user_id)
        return settings or {
            "user_id": user_id,
            "default_quality": "720p",
            "download_mode": "manual",
            "cleanup_timer": 600,
        }

    async def update_user_setting(self, user_id: int, setting: str, value: Any) -> None:
        """Update a specific user setting."""
        if setting not in USER_SETTING_COLUMNS:
            raise ValueError(f"Unknown user setting: {setting!r}")

        await self.get_user_settings(user_id)  # make sure the row exists
        await self.connection.execute(
            f"""UPDATE user_settings SET {setting} = ?, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?""",
            (value, user_id)
        )
        await self.connection.commit()

    # ==================== Active Tasks ====================

    async def create_task(self, task_data: Dict[str, Any]) -> str:
        """Create a new download task."""
        await self.connection.execute(
            """INSERT INTO active_tasks 
               (task_id, user_id, chat_id, message_id, task_type, playlist_url, 
                playlist_title, total_videos, current_index, selected_indices, quality, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_data["task_id"],
                task_data["user_id"],
                task_data["chat_id"],
                task_data.get("message_id"),
                task_data["task_type"],
                task_data.get("playlist_url"),
                task_data.get("playlist_title"),
                task_data.get("total_videos", 0),
                task_data.get("current_index", 0),
                json.dumps(sorted(task_data.get("selected_indices", []))),
                task_data.get("quality"),
                task_data.get("status", "pending"),
            )
        )
        await self.connection.commit()
        return task_data["task_id"]

    async def update_task(self, task_id: str, updates: Dict[str, Any]) -> None:
        """Update task progress/status."""
        if not updates:
            return
        unknown = set(updates) - TASK_COLUMNS
        if unknown:
            raise ValueError(f"Unknown task columns: {sorted(unknown)}")

        updates = dict(updates)
        if "selected_indices" in updates and not isinstance(updates["selected_indices"], str):
            updates["selected_indices"] = json.dumps(sorted(updates["selected_indices"]))

        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        values = list(updates.values()) + [task_id]

        await self.connection.execute(
            f"UPDATE active_tasks SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE task_id = ?",
            values
        )
        await self.connection.commit()

    @staticmethod
    def _row_to_task(row) -> Dict[str, Any]:
        task = dict(row)
        try:
            task["selected_indices"] = json.loads(task["selected_indices"] or "[]")
        except (TypeError, ValueError):
            task["selected_indices"] = []
        return task

    async def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Get task by ID."""
        async with self.connection.execute(
            "SELECT * FROM active_tasks WHERE task_id = ?",
            (task_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return self._row_to_task(row) if row else None

    async def get_pending_tasks(self, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get all pending/in_progress tasks for resume logic."""
        query = "SELECT * FROM active_tasks WHERE status IN ('pending', 'in_progress')"
        params: tuple = ()

        if user_id is not None:
            query += " AND user_id = ?"
            params = (user_id,)

        async with self.connection.execute(query, params) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_task(row) for row in rows]

    async def delete_task(self, task_id: str) -> None:
        """Delete completed or cancelled task."""
        await self.connection.execute(
            "DELETE FROM active_tasks WHERE task_id = ?",
            (task_id,)
        )
        await self.connection.commit()

    async def complete_task(self, task_id: str) -> None:
        """Mark task as completed."""
        await self.update_task(task_id, {"status": "completed"})

    async def purge_finished_tasks(self, max_age_days: int = 7) -> int:
        """Delete finished (completed/cancelled/failed) tasks older than max_age_days."""
        placeholders = ",".join("?" for _ in FINISHED_STATUSES)
        cursor = await self.connection.execute(
            f"""DELETE FROM active_tasks
                WHERE status IN ({placeholders})
                AND updated_at < datetime('now', ?)""",
            (*FINISHED_STATUSES, f"-{int(max_age_days)} days")
        )
        await self.connection.commit()
        return cursor.rowcount or 0

    # ==================== Download History ====================

    async def add_to_history(self, data: Dict[str, Any]) -> None:
        """Add download to history."""
        await self.get_user_settings(data["user_id"])
        await self.connection.execute(
            """INSERT INTO download_history 
               (user_id, video_id, video_title, video_url, file_type, quality, file_size)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                data["user_id"],
                data.get("video_id"),
                data.get("video_title"),
                data.get("video_url"),
                data.get("file_type"),
                data.get("quality"),
                data.get("file_size"),
            )
        )
        await self.connection.commit()

    async def get_user_history(self, user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        """Get user's download history."""
        async with self.connection.execute(
            """SELECT * FROM download_history 
               WHERE user_id = ? 
               ORDER BY downloaded_at DESC, id DESC
               LIMIT ?""",
            (user_id, limit)
        ) as cursor:
            rows = await cursor.fetchall()

        return [dict(row) for row in rows]


# Global database instance
db: Optional[Database] = None


async def init_database() -> Database:
    """Initialize and return database instance."""
    global db
    db = await Database.get_instance()
    return db


async def close_database() -> None:
    """Close database connection."""
    global db
    if db:
        await db.close()
        Database._instance = None
        db = None
