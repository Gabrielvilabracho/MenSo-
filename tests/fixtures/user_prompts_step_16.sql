CREATE TABLE IF NOT EXISTS user_prompts (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    message_id TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (session_id, message_id)
);

-- Keep sessions created only by internal capture out of the memory context.
CREATE TABLE IF NOT EXISTS prompt_only_sessions (
    session_id TEXT NOT NULL PRIMARY KEY REFERENCES sessions(id)
);
