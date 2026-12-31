"""主归档数据层。所有外部 ID 都只在对应来源内解释。"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from . import postgres

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    source_hash TEXT
);
CREATE TABLE IF NOT EXISTS groups (
    account_id TEXT NOT NULL REFERENCES accounts,
    group_id TEXT NOT NULL,
    group_name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('group','private')),
    observed_at INTEGER NOT NULL,
    PRIMARY KEY (account_id, group_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS people (
    person_id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts,
    sender_id TEXT NOT NULL,
    UNIQUE (account_id, sender_id)
);
CREATE TABLE IF NOT EXISTS members (
    account_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    account_name TEXT NOT NULL,
    group_nickname TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    PRIMARY KEY (account_id, group_id, sender_id),
    FOREIGN KEY (account_id, group_id) REFERENCES groups,
    FOREIGN KEY (account_id, sender_id) REFERENCES people(account_id, sender_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS aliases (
    account_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (account_id, group_id, sender_id, kind, name),
    FOREIGN KEY (account_id, group_id, sender_id) REFERENCES members
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS aliases_name ON aliases(account_id, name);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    account_name TEXT NOT NULL,
    group_nickname TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    type INTEGER NOT NULL,
    content TEXT NOT NULL,
    reply_to TEXT,
    position INTEGER NOT NULL,
    observed_at INTEGER NOT NULL,
    UNIQUE (account_id, group_id, message_id),
    FOREIGN KEY (account_id, group_id) REFERENCES groups
);
CREATE INDEX IF NOT EXISTS messages_timeline
    ON messages(account_id, group_id, timestamp, position, id);
CREATE INDEX IF NOT EXISTS messages_author
    ON messages(account_id, sender_id, timestamp);
CREATE INDEX IF NOT EXISTS messages_reply
    ON messages(account_id, group_id, reply_to) WHERE reply_to IS NOT NULL;
CREATE TABLE IF NOT EXISTS imports (
    account_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    row_count INTEGER NOT NULL,
    PRIMARY KEY (account_id, file_sha256),
    FOREIGN KEY (account_id, group_id) REFERENCES groups
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    first_id INTEGER NOT NULL,
    last_id INTEGER NOT NULL,
    message_ids TEXT NOT NULL,
    content TEXT NOT NULL,
    fingerprint BLOB NOT NULL,
    UNIQUE (account_id, group_id, fingerprint),
    FOREIGN KEY (account_id, group_id) REFERENCES groups
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(tokens, tokenize='unicode61', detail=none);
CREATE TRIGGER IF NOT EXISTS chunks_delete_fts AFTER DELETE ON chunks
BEGIN
    DELETE FROM chunk_fts WHERE rowid=old.id;
END;
CREATE TABLE IF NOT EXISTS embeddings (
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (chunk_id, model)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS embeddings_model ON embeddings(model, chunk_id);
CREATE TABLE IF NOT EXISTS qdrant_state (
    id INTEGER PRIMARY KEY CHECK(id=1),
    secret BLOB NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    ready INTEGER NOT NULL DEFAULT 0,
    points INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS qdrant_pending (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS queue_vector AFTER INSERT ON embeddings
WHEN EXISTS (SELECT 1 FROM qdrant_state)
BEGIN
    INSERT INTO qdrant_pending(chunk_id) VALUES(new.chunk_id);
END;
-- 导入可能只更新发送人或时间，片段指纹未必变化。核对过滤字段后才恢复远端检索。
CREATE TRIGGER IF NOT EXISTS invalidate_vectors AFTER INSERT ON imports
BEGIN
    UPDATE qdrant_state SET ready=0;
END;
"""


def map_local(db):
    if isinstance(db, sqlite3.Connection):
        db.execute("PRAGMA mmap_size=1073741824")


def exists(path):
    return postgres.active(path) or Path(path).is_file()


def readonly(path):
    if postgres.active(path):
        return postgres.Archive(readonly=True)
    db = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True, timeout=8)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=8000")
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    return db


def connect(path: str | Path) -> sqlite3.Connection | postgres.Archive:
    """创建或打开私有库。调用方应在本地私有目录存放，使用完毕显式关闭。"""
    if postgres.active(path):
        return postgres.Archive()
    if str(path) != ":memory:":
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 避免 SQLite 按宽松的 umask 创建含聊天记录的文件。
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
    conn = sqlite3.connect(path, timeout=30, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-65536")
        conn.executescript(_SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn
