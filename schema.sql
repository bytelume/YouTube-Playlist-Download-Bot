-- User Settings Table
CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER PRIMARY KEY,
    default_quality TEXT DEFAULT '720p',
    download_mode TEXT DEFAULT 'manual',
    cleanup_timer INTEGER DEFAULT 600,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Active Tasks Table (for resume logic)
CREATE TABLE IF NOT EXISTS active_tasks (
    task_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER,
    task_type TEXT NOT NULL,
    playlist_url TEXT,
    playlist_title TEXT,
    total_videos INTEGER DEFAULT 0,
    current_index INTEGER DEFAULT 0,
    selected_indices TEXT,
    quality TEXT,
    status TEXT DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES user_settings(user_id)
);

-- Download History Table
CREATE TABLE IF NOT EXISTS download_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    video_id TEXT,
    video_title TEXT,
    video_url TEXT,
    file_type TEXT,
    quality TEXT,
    file_size INTEGER,
    downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES user_settings(user_id)
);

-- Create indexes for better performance
CREATE INDEX IF NOT EXISTS idx_tasks_user_id ON active_tasks(user_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON active_tasks(status);
CREATE INDEX IF NOT EXISTS idx_history_user_id ON download_history(user_id);