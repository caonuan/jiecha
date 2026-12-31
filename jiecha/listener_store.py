"""副号监听本地状态库（secondary.sqlite3）：群绑定、出站回显核对与游标事务落盘。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import uuid

from .agent import INBOX_SCHEMA, _hash
from .inbox import _scope
from . import media

_SCHEMA = INBOX_SCHEMA + media.SCHEMA + """
CREATE TABLE IF NOT EXISTS desktop_echoes (
    scope TEXT NOT NULL, task TEXT NOT NULL, bubble_hash TEXT NOT NULL, answer_hash TEXT NOT NULL,
    event_id TEXT, PRIMARY KEY(scope,task), UNIQUE(scope,event_id)
);
CREATE TABLE IF NOT EXISTS echo_sources (
    scope TEXT NOT NULL, task TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(scope,task)
);
CREATE TABLE IF NOT EXISTS desktop_replies (
    scope TEXT NOT NULL, event_id TEXT NOT NULL, source_event TEXT NOT NULL,
    PRIMARY KEY(scope,event_id)
);
CREATE TABLE IF NOT EXISTS desktop_listener (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), gid TEXT NOT NULL, title TEXT NOT NULL,
    cursor TEXT NOT NULL DEFAULT '[]', checked INTEGER DEFAULT 0, gaps INTEGER DEFAULT 0,
    unknown INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS desktop_rooms (
    gid TEXT PRIMARY KEY, title TEXT UNIQUE NOT NULL, nickname TEXT NOT NULL,
    cursor TEXT NOT NULL DEFAULT '[]', checked INTEGER DEFAULT 0, gaps INTEGER DEFAULT 0,
    unknown INTEGER DEFAULT 0
);
"""


@contextmanager
def database(home):
    if home.is_symlink() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise PermissionError
    path = home / "secondary.sqlite3"
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    with (home / "listener.lock").open("a") as lock, closing(sqlite3.connect(path, timeout=8)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA busy_timeout=8000")
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(_SCHEMA)
        yield db


def bind(db, title):
    if not isinstance(title, str) or not 0 < len(title) <= 256 or not title.isprintable():
        raise ValueError
    # 新建独立的本地群。桌面标题无法证明其对应的主号原始群 ID。
    with db:
        db.execute("INSERT INTO desktop_listener(singleton,gid,title) VALUES(1,?,?)",
                   ("local-" + uuid.uuid4().hex, title))


def rooms(db):
    main = db.execute("SELECT * FROM desktop_listener").fetchone()
    return {r["title"]: r for r in (main, *db.execute("SELECT * FROM desktop_rooms"))}


def remember(db, title, nickname):
    if not isinstance(title, str) or not 0 < len(title) <= 256 or not title.isprintable():
        raise ValueError
    if title not in rooms(db):
        with db:
            db.execute("INSERT INTO desktop_rooms(gid,title,nickname) VALUES(?,?,?)",
                       ("local-" + uuid.uuid4().hex, title, nickname))
    return rooms(db)[title]


def _match_echo(db, scope, event, now):
    # 只接受新增的本机出站气泡。不能从归档昵称推断方向，也不改写原发送结果。
    # 只收模式不初始化投递表。补采时间不能用已被游标时间抬高的入库值。
    if not db.execute("SELECT 1 FROM desktop_echoes WHERE scope=? AND event_id IS NULL LIMIT 1",
                      (scope,)).fetchone():
        return
    stamp = min(now, event.get("stamp", now))
    source = event.get("anchored_reply")
    if source:
        stamp = now
    matches = db.execute("""
        SELECT e.task FROM desktop_echoes e JOIN bot_delivery d USING(scope,task)
        WHERE e.scope=? AND e.bubble_hash=? AND d.kind='reply' AND d.status='unknown'
          AND d.stamp BETWEEN ? AND ? LIMIT 2
    """, (scope, hashlib.sha256(event["body"].encode()).hexdigest(), now-30, stamp)).fetchall()
    if len(matches) == 1 and (not source or matches[0][0] == _hash("reply", source)):
        db.execute("""UPDATE desktop_echoes SET event_id=?
                      WHERE scope=? AND task=? AND event_id IS NULL""",
                   (event["id"], scope, matches[0][0]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='echo_sources'").fetchone():
            db.execute("""INSERT OR IGNORE INTO desktop_replies SELECT scope,?,source FROM echo_sources
                          WHERE scope=? AND task=?""", (event["id"], scope, matches[0][0]))


def save(db, state, frame, now, *, inserted=None, unread=0, include_media=False):
    """和游标在同一事务内去重入库。写入异常时，下次从上次提交的视口恢复。"""
    cursor, events = frame["cursor"], frame["events"]
    if (not isinstance(cursor, list) or not 1 <= len(cursor) <= 512
            or not all(re.fullmatch("[0-9a-f]{64}", x) for x in cursor)
            or not isinstance(events, list) or len(events) > (512 if frame.get("recovered") else len(cursor))
            or type(frame["gap"]) is not bool or type(frame["unknown"]) is not int
            or not 0 <= frame["unknown"] <= len(cursor)
            or events and (state["cursor"] == "[]" and not (0 < len(events) <= unread)
                           or frame["gap"] and not frame.get("recovered"))):
        raise ValueError
    packed = json.dumps(cursor)
    if not events and packed == state["cursor"] and 0 <= now - state["checked"] < 30:
        return 0
    outbound = Counter(e["body"] for e in events if e["sender"] == "self")
    added, count = [], 0
    with db:
        for event in events:
            sender, body = event["sender"], event["body"]
            own = sender == "self"
            if own:
                from .live import binding
                sender = "display:" + binding(db, state["gid"])[2]
            if (not re.fullmatch("[0-9a-f]{24}", event["id"])
                    or not (sender == "unknown" or sender.startswith("display:") and len(sender) <= 136)
                    or not body.strip() or len(body) > 65536 or "\x00" in body + sender):
                raise ValueError
            ev_stamp = event.get("stamp", 0)
            if frame["gap"]:
                min_bound = (state["checked"] // 60) * 60 if ev_stamp and ev_stamp % 60 == 0 else state["checked"]
                ok_lower = ev_stamp >= min_bound if ev_stamp % 60 == 0 else ev_stamp > min_bound
                if not (ok_lower and ev_stamp <= now):
                    raise ValueError
            stamp = now
            if frame.get("recovered") or frame.get("resumed"):
                stamp = max(state["checked"], min(now, event.get("stamp", now)))
            if db.execute("""INSERT INTO bot_inbox(scope,event_id,sender,body,stamp)
                VALUES(?,?,?,?,?) ON CONFLICT(scope,event_id) DO NOTHING""",
                (_scope(state["gid"]), event["id"], sender, body, stamp)).rowcount:
                count += 1
                if "media" in event:
                    media.enqueue(db, state["gid"], event, now)
                    if include_media and not (frame["gap"] or frame.get("resumed") or frame.get("recovered")):
                        # 仅提供本屏真实增量的关联线索，文件路径和识别内容不进入队列。
                        added.append({k: event[k] for k in ("id", "body", "sender", "media")})
                    continue  # 图片、视频及转写都不作为指令或追问。
                if own and outbound[body] == 1 and not frame["gap"] and not frame.get("resumed") and state["cursor"] != "[]":
                    _match_echo(db, _scope(state["gid"]), event, now)
                # 断档只转交本屏未读尾部、时间仍新鲜的入站候选。是否接话还须核对侧栏增量和正文提及。
                # 微信时间只精确到分钟时，允许最前面那一分钟的舍入误差。
                recent_tail = (
                    frame["gap"] and unread and event["id"] in frame.get("tail", ())
                    and now - ev_stamp < (120 if ev_stamp % 60 == 0 else 60)
                )
                if not own and (not frame.get("recovered") or recent_tail or
                                (unread and not frame["gap"] and event["id"] in frame.get("anchored_tail", ()))):
                    # relay 随时可能清空本行发言人和正文。仅给新写入的入站引文留本轮凭据。
                    fresh = not (frame["gap"] or frame.get("recovered") or frame.get("resumed"))
                    if "\n" in body and (fresh or "@" in body or "＠" in body):
                        event = dict(event, _fresh_quote=fresh,
                                     _inbox_receipt=_hash(_scope(state["gid"]), event["id"], sender, body))
                    added.append(event)
        table = "desktop_listener" if "singleton" in state.keys() else "desktop_rooms"
        changed = db.execute(f"""UPDATE {table} SET cursor=?,checked=?,gaps=gaps+?,unknown=?
            WHERE gid=? AND cursor=?""", (packed, int(now), frame["gap"], frame["unknown"],
                                          state["gid"], state["cursor"]))
        if changed.rowcount != 1:
            raise RuntimeError
    if inserted is not None:
        inserted.extend(added)
    return count
