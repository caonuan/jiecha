"""统一 SQLite 安全连接器：强制 WAL、busy_timeout、trusted_schema=OFF、0600 原子建档与进程级一次建表。"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import threading

_INIT_LOCK = threading.Lock()
_INIT_DONE: set[tuple[str, str]] = set()


def open_db(
    path: str | Path,
    *,
    readonly: bool = False,
    timeout: float = 8.0,
    busy_ms: int = 8000,
    foreign_keys: bool = False,
    schema: str | None = None,
    schema_tag: str = "",
    check_table: str | None = None,
) -> sqlite3.Connection | None:
    p = Path(path)
    if p.is_symlink():
        raise PermissionError(f"拒绝打开软链数据库: {p.name}")
    if readonly:
        if not p.is_file() or not p.stat().st_size:
            return None
        conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=timeout)
    else:
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(p, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        conn = sqlite3.connect(str(p), timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
        conn.execute("PRAGMA trusted_schema=OFF")
        if foreign_keys:
            conn.execute("PRAGMA foreign_keys=ON")
        if readonly:
            if check_table and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (check_table,)
            ).fetchone():
                conn.close()
                return None
            return conn
        key = (str(p.resolve()), schema_tag)
        need_init = False
        with _INIT_LOCK:
            if key not in _INIT_DONE:
                need_init = True
        if not need_init and check_table:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (check_table,)
            ).fetchone():
                need_init = True
        if need_init:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            if schema:
                conn.executescript(schema)
            with _INIT_LOCK:
                _INIT_DONE.add(key)
        else:
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn
    except BaseException:
        conn.close()
        raise
