"""高频动画表情（表情包）被动采样、按群隔离去重队列与视觉语义描述。"""
from __future__ import annotations

import errno
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

from . import avatars, inbox, media_spool, safety

SPOOL = media_spool.SPOOL
MAX_STICKER_BYTES = 2 * 1024**2
STICKER_MATCH_THRESHOLD = 1.6

SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_stickers(
  scope TEXT NOT NULL, local_gid TEXT NOT NULL, thumb TEXT NOT NULL,
  token TEXT, sha TEXT NOT NULL, bytes INTEGER NOT NULL,
  status TEXT NOT NULL, attempts INTEGER DEFAULT 0, seen_count INTEGER DEFAULT 1,
  updated REAL NOT NULL, due REAL NOT NULL, description TEXT, detail TEXT,
  PRIMARY KEY(scope, thumb)
);
CREATE INDEX IF NOT EXISTS sticker_due ON desktop_stickers(status, due);

CREATE TABLE IF NOT EXISTS desktop_sticker_events(
  scope TEXT NOT NULL, local_gid TEXT NOT NULL, row_id TEXT NOT NULL,
  sender TEXT NOT NULL, thumb TEXT NOT NULL, stamp REAL NOT NULL,
  PRIMARY KEY(scope, row_id)
);
CREATE INDEX IF NOT EXISTS sticker_events_recent ON desktop_sticker_events(scope, stamp DESC);
"""


def exists(db):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='desktop_stickers' AND type='table'"
    ).fetchone())


def path_for(spool, token):
    return media_spool.path_for(spool, "wx-sticker-", token)


def _unlink_spool(spool, token):
    media_spool.unlink_spool(spool, "wx-sticker-", token)


def _valid_stamp(value):
    return media_spool.valid_stamp(value)


def _check_file(f):
    media_spool.check_file(f, max_bytes=MAX_STICKER_BYTES, label="表情包交接")


def ingest(db, local_gid, items, now, *, spool=None):
    """登记本屏被动采样的动画表情；同群感知哈希命中时直接复用已有识别，不重复排队。"""
    spool = SPOOL if spool is None else spool
    if not items or not exists(db) or not _valid_stamp(now):
        return 0
    scope = inbox._scope(local_gid)
    known = [
        (row["thumb"], row["status"])
        for row in db.execute(
            """SELECT thumb, status FROM desktop_stickers
               WHERE scope=? AND (status IN ('ready','pending') OR (status='failed' AND updated>=?))""",
            (scope, now - 86400),
        )
    ]
    enqueued = 0
    with db:
        for item in items[:12]:
            if not isinstance(item, dict):
                continue
            thumb = item.get("thumb") or ""
            row_id = str(item.get("row_id") or "").strip()[:128]
            if not row_id or not avatars.valid_thumb(thumb):
                continue
            sender = (item.get("sender") or "").strip()[:128]
            stamp = item.get("ts")
            stamp = float(stamp) if _valid_stamp(stamp) else float(now)
            file_info = item.get("file")

            matched_thumb = None
            for k_thumb, _ in known:
                if avatars.same_thumb(thumb, k_thumb, threshold=STICKER_MATCH_THRESHOLD):
                    matched_thumb = k_thumb
                    break

            canonical = matched_thumb or thumb
            ev_cur = db.execute(
                """INSERT OR IGNORE INTO desktop_sticker_events(scope,local_gid,row_id,sender,thumb,stamp)
                   VALUES(?,?,?,?,?,?)""",
                (scope, local_gid, row_id, sender, canonical, stamp),
            )
            is_new_event = ev_cur.rowcount > 0
            if sender:
                db.execute(
                    """UPDATE desktop_sticker_events SET sender=?
                       WHERE scope=? AND row_id=? AND (sender='' OR sender='unknown')""",
                    (sender, scope, row_id),
                )

            if matched_thumb:
                if is_new_event:
                    db.execute(
                        "UPDATE desktop_stickers SET seen_count=seen_count+1, updated=? WHERE scope=? AND thumb=?",
                        (now, scope, matched_thumb),
                    )
                if isinstance(file_info, dict) and file_info.get("token"):
                    _unlink_spool(spool, file_info["token"])
                continue

            if not isinstance(file_info, dict):
                continue
            try:
                _check_file(file_info)
            except ValueError:
                continue

            # 同群同 SHA 已识别时直接复用
            same_sha = db.execute(
                """SELECT description, detail FROM desktop_stickers
                   WHERE scope=? AND sha=? AND status='ready' AND description IS NOT NULL LIMIT 1""",
                (scope, file_info["sha"]),
            ).fetchone()
            if same_sha:
                db.execute(
                    """INSERT INTO desktop_stickers
                       (scope,local_gid,thumb,token,sha,bytes,status,attempts,seen_count,updated,due,description,detail)
                       VALUES(?,?,?,NULL,?,?,'ready',0,1,?,?,?,?)
                       ON CONFLICT(scope,thumb) DO UPDATE SET
                         seen_count=seen_count+1, updated=excluded.updated""",
                    (scope, local_gid, thumb, file_info["sha"], file_info["size"],
                     now, now, same_sha["description"], same_sha["detail"] or "reused"),
                )
                _unlink_spool(spool, file_info["token"])
                known.append((thumb, "ready"))
                continue

            existing = db.execute(
                "SELECT 1 FROM desktop_stickers WHERE scope=? AND thumb=?",
                (scope, thumb),
            ).fetchone()
            if existing:
                if is_new_event:
                    db.execute(
                        "UPDATE desktop_stickers SET seen_count=seen_count+1, updated=? WHERE scope=? AND thumb=?",
                        (now, scope, thumb),
                    )
                _unlink_spool(spool, file_info["token"])
                known.append((thumb, "pending"))
                continue

            db.execute(
                """INSERT INTO desktop_stickers
                   (scope,local_gid,thumb,token,sha,bytes,status,attempts,seen_count,updated,due,description,detail)
                   VALUES(?,?,?,?,?,?,'pending',0,1,?,?,NULL,NULL)""",
                (scope, local_gid, thumb, file_info["token"], file_info["sha"], file_info["size"], now, now),
            )
            known.append((thumb, "pending"))
            enqueued += 1

        # 仅保留每群最近 200 条表情事件索引与前 500 条表情定义，控制表体积
        db.execute(
            """DELETE FROM desktop_sticker_events WHERE scope=? AND row_id NOT IN (
                   SELECT row_id FROM desktop_sticker_events WHERE scope=? ORDER BY stamp DESC LIMIT 200
               )""",
            (scope, scope),
        )
        db.execute(
            """DELETE FROM desktop_stickers WHERE scope=? AND status<>'pending' AND thumb NOT IN (
                   SELECT thumb FROM desktop_stickers WHERE scope=? ORDER BY seen_count DESC, updated DESC LIMIT 500
               )""",
            (scope, scope),
        )
    return enqueued


def cleanup(queue, spool=None):
    spool = SPOOL if spool is None else spool
    if not exists(queue):
        return
    pending = {
        row[0] for row in queue.execute(
            "SELECT token FROM desktop_stickers WHERE status='pending' AND token IS NOT NULL"
        )
    }
    media_spool.cleanup_prefix(spool, "wx-sticker-", pending)


def _read_spool(spool, job):
    if job["scope"] != inbox._scope(job["local_gid"]):
        raise ValueError("表情包作用域不符")
    p = path_for(spool, job["token"])
    with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        st = os.fstat(src.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1
                or st.st_size != job["bytes"] or not 0 < st.st_size <= MAX_STICKER_BYTES):
            raise ValueError("表情包交接文件异常")
        data = src.read(job["bytes"] + 1)
    if len(data) != job["bytes"] or hashlib.sha256(data).hexdigest() != job["sha"]:
        raise ValueError("表情包摘要不符")
    if not data.startswith(b"\xff\xd8\xff"):
        raise ValueError("表情包非JPEG")
    return data


def work(queue, home, spool=None):
    """供后台媒体进程最低优先级空闲处理 1 条待识别表情包，高频表情优先。"""
    spool = SPOOL if spool is None else spool
    if not exists(queue):
        return False
    cur = queue.execute(
        """SELECT * FROM desktop_stickers WHERE status='pending' AND due<=?
           ORDER BY seen_count DESC, updated DESC LIMIT 1""",
        (time.time(),),
    )
    row = cur.fetchone()
    if not row:
        return False
    from . import autonomous, models
    job = dict(zip([v[0] for v in cur.description], row))
    key = (job["scope"], job["thumb"])
    status = "ready"
    desc = None
    detail = "vision"
    try:
        frame = _read_spool(spool, job)
        with autonomous.budget(25):
            text = models.vision_sticker(frame).strip()
        text = re.sub(r"\s+", " ", text).strip("「」\"'。.")[:60]
        if not text or safety.untrusted(text) or safety.violation(text, request=True):
            raise ValueError("表情包描述未通过校验")
        desc = text
    except sqlite3.OperationalError:
        raise
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS):
            with queue:
                queue.execute(
                    "UPDATE desktop_stickers SET due=?,detail='storage_error' WHERE scope=? AND thumb=? AND status='pending'",
                    (time.time() + 60, *key),
                )
            return True
        detail = type(exc).__name__
        status = "failed" if job["attempts"] >= 1 or isinstance(exc, (FileNotFoundError, ValueError, PermissionError)) else "pending"
    with queue:
        queue.execute(
            """UPDATE desktop_stickers SET attempts=attempts+1, status=?, description=?, detail=?,
               due=?, token=CASE WHEN ?<>'pending' THEN NULL ELSE token END
               WHERE scope=? AND thumb=? AND status='pending' AND sha=?""",
            (status, desc, detail, time.time() + 15, status, *key, job["sha"]),
        )
    if status != "pending" and job.get("token"):
        _unlink_spool(spool, job["token"])
    print("表情识别", status, detail, flush=True)
    return True


def load_recent_for_group(home, local_gid, *, since=None, limit=32):
    """只读读取本群近期已识别的表情包事件，用于把【近期群聊】里的 [动画表情] 补成可读语义。"""
    if not home or not local_gid:
        return []
    cutoff = float(since) if since is not None else 0.0
    try:
        with inbox._open(Path(home)) as (db, _):
            if db is None or not exists(db):
                return []
            scope = inbox._scope(local_gid)
            rows = db.execute(
                """SELECT e.sender, e.stamp, s.description
                   FROM desktop_sticker_events e
                   JOIN desktop_stickers s ON s.scope=e.scope AND s.thumb=e.thumb
                   WHERE e.scope=? AND s.status='ready' AND s.description IS NOT NULL
                     AND e.stamp>=?
                   ORDER BY e.stamp DESC LIMIT ?""",
                (scope, cutoff, limit),
            ).fetchall()
            return [
                dict(
                    sender=row["sender"].removeprefix("display:"),
                    timestamp=float(row["stamp"]),
                    description=row["description"],
                )
                for row in reversed(rows)
            ]
    except sqlite3.Error:
        return []
