CREATE TABLE IF NOT EXISTS sessions (
    id TEXT NOT NULL PRIMARY KEY,
    project TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    summary TEXT,
    ended_at TEXT
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    kind TEXT NOT NULL DEFAULT 'memory' CHECK (kind IN ('memory', 'session_summary', 'ambiguous'))
);

CREATE TABLE IF NOT EXISTS observation_versions (
    id INTEGER PRIMARY KEY,
    observation_id INTEGER NOT NULL REFERENCES observations(id),
    editor_session_id TEXT NOT NULL REFERENCES sessions(id),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    edited_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
CREATE INDEX IF NOT EXISTS idx_observations_session_id ON observations(session_id);

CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts USING fts5(
    title,
    content,
    content='observations',
    content_rowid='id',
    tokenize='trigram remove_diacritics 1'
);

CREATE TRIGGER IF NOT EXISTS observations_fts_insert
AFTER INSERT ON observations
BEGIN
    INSERT INTO observations_fts(rowid, title, content)
    VALUES (new.id, new.title, new.content);
END;

CREATE TRIGGER IF NOT EXISTS observations_fts_update
AFTER UPDATE ON observations
BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, title, content)
    VALUES ('delete', old.id, old.title, old.content);
    INSERT INTO observations_fts(rowid, title, content)
    VALUES (new.id, new.title, new.content);
END;

CREATE TRIGGER IF NOT EXISTS observations_fts_delete
AFTER DELETE ON observations
BEGIN
    INSERT INTO observations_fts(observations_fts, rowid, title, content)
    VALUES ('delete', old.id, old.title, old.content);
END;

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

CREATE VIRTUAL TABLE IF NOT EXISTS prompts_fts USING fts5(
    content,
    content='user_prompts',
    content_rowid='id',
    tokenize='trigram remove_diacritics 1'
);

CREATE TRIGGER IF NOT EXISTS prompts_fts_insert
AFTER INSERT ON user_prompts
BEGIN
    INSERT INTO prompts_fts(rowid, content)
    VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS prompts_fts_update
AFTER UPDATE ON user_prompts
BEGIN
    INSERT INTO prompts_fts(prompts_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
    INSERT INTO prompts_fts(rowid, content)
    VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS prompts_fts_delete
AFTER DELETE ON user_prompts
BEGIN
    INSERT INTO prompts_fts(prompts_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
END;

CREATE TABLE IF NOT EXISTS menso_schema_migrations (
    name TEXT NOT NULL PRIMARY KEY
);
