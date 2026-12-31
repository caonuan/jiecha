"""归档媒体原件按群和平台编号关联，仅接受标准图像格式作为直接预览。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from . import media_store, sqlite_util


def _standard_image(header: bytes) -> bool:
    return (
        header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
        or (len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP")
    )


def store_preview(home, sha, size):
    with media_store.verified(home, sha, size) as source:
        header = source.read(12)
    if not _standard_image(header):
        raise ValueError("不支持的非标准图像封装")
    return sha, size


def prepare(home, db, *, batch=None, precomputed=None):
    """第一次升级扫描全部旧件，之后仅处理本批回执。省略 batch 可手工补齐。"""
    upgrade = not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mac_jobs'").fetchone()
    db.execute("""CREATE TABLE IF NOT EXISTS previews(
        original TEXT PRIMARY KEY, sha TEXT NOT NULL, size INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS mac_jobs(
        gid TEXT, mid TEXT, kind TEXT, sha TEXT, variant TEXT, status TEXT, attempts INTEGER DEFAULT 0,
        due REAL DEFAULT 0, detail TEXT, summary TEXT, origin TEXT, PRIMARY KEY(gid,mid))""")
    db.execute("CREATE INDEX IF NOT EXISTS mac_due ON mac_jobs(status,due)")
    db.execute("CREATE INDEX IF NOT EXISTS mac_digest ON mac_jobs(gid,kind,sha)")
    # 仅记录已核验为标准格式的预览，核验失败时不送给视觉模型。
    db.execute("CREATE TABLE IF NOT EXISTS preview_v2(original TEXT PRIMARY KEY)")
    where, args = "1", ()
    if batch and not upgrade:
        gid, mids = batch
        where = "gid=? AND mid IN (" + ",".join("?" for _ in mids) + ")"
        args = (gid, *mids)
    missing = db.execute(f"""SELECT DISTINCT sha,size FROM assets
        WHERE {where} AND kind='image' AND NOT EXISTS (
            SELECT 1 FROM preview_v2 WHERE original=assets.sha)""", args).fetchall()
    for original, size in missing:
        if precomputed and original in precomputed:
            thumb, length = precomputed[original]
        else:
            try:
                thumb, length = store_preview(home, original, size)
            except (OSError, ValueError):
                continue
        db.execute("INSERT OR REPLACE INTO previews VALUES(?,?,?)", (original, thumb, length))
        db.execute("INSERT OR IGNORE INTO preview_v2 VALUES(?)", (original,))
    db.execute(f"""INSERT INTO mac_jobs(gid,mid,kind,sha,variant,status)
        SELECT gid,mid,kind,sha,variant,'pending' FROM assets WHERE {where}
        ON CONFLICT(gid,mid) DO UPDATE SET kind=excluded.kind,sha=excluded.sha,variant=excluded.variant,
          status='pending',attempts=0,due=0,detail=NULL,summary=NULL,origin=NULL
        WHERE mac_jobs.kind<>excluded.kind OR mac_jobs.sha<>excluded.sha OR mac_jobs.variant<>excluded.variant""", args)


def lookup(home, rows):
    """rows 只能来自已授权的主库查询。缩略图单独保存，不冒充完整图片。"""
    path = Path(home) / "mac-media.sqlite3"
    if not rows or path.is_symlink() or not path.is_file():
        return {}
    result = {}
    try:
        conn = sqlite_util.open_db(path, readonly=True, timeout=5, busy_ms=5000, check_table="assets")
        if conn is None:
            return {}
        with closing(conn) as db:
            for key, gid, mid, typ in rows:
                row = db.execute("""SELECT a.kind,coalesce(p.sha,a.sha),coalesce(p.size,a.size)
                    FROM assets a LEFT JOIN previews p ON a.sha=p.original
                    WHERE a.gid=? AND a.mid=? AND a.variant='full'
                    AND (a.kind='video' OR p.sha IS NOT NULL)""", (gid, mid)).fetchone()
                if row and {"image": 1, "video": 3}.get(row[0]) == typ and media_store.present(home, *row[1:]):
                    result[key] = dict(kind=row[0], sha=row[1], size=row[2])
    except (sqlite3.Error, PermissionError):
        return {}
    return result


def statuses(home, rows):
    """只返回当前版本、类型和已授权消息均吻合的识别状态，不返回正文或文件标识。"""
    path = Path(home) / "mac-media.sqlite3"
    if not rows or path.is_symlink() or not path.is_file():
        return {}
    result = {}
    try:
        conn = sqlite_util.open_db(path, readonly=True, timeout=5, busy_ms=5000, check_table="mac_jobs")
        if conn is None:
            return {}
        with closing(conn) as db:
            for key, gid, mid, typ in rows:
                row = db.execute("""SELECT kind,status,attempts,detail,variant FROM mac_jobs
                    JOIN assets USING(gid,mid,kind,sha,variant) WHERE gid=? AND mid=?""", (gid, mid)).fetchone()
                if row and {"image": 1, "video": 3}.get(row[0]) == typ:
                    result[key] = tuple(row)
    except (sqlite3.Error, PermissionError):
        return {}
    return result
