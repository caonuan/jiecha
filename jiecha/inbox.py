"""只读查询副号各群。仅本机绑定的随机群 ID 可访问，不接受按名称匹配。"""
from contextlib import closing, contextmanager
import json
import sqlite3

from .agent import inbox_scope


@contextmanager
def _open(home):
    path = home / "secondary.sqlite3"
    if not path.is_file() or path.is_symlink():
        yield None, None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=8)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA busy_timeout=8000")
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_listener'")
        state = db.execute("SELECT * FROM desktop_listener").fetchone() if exists.fetchone() else None
        yield db, state


def _scope(gid):
    return inbox_scope(False, "secondary", gid)


def reply_events(home, gid, events):
    """只认同群自动回复回执，不从显示名推断哪条是助手写的。"""
    with _open(home) as (db, state):
        if not state or not events:
            return set()
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "bot_delivery" not in tables:
            return set()
        cols = {r[1] for r in db.execute("PRAGMA table_info(bot_delivery)")}
        match_expr = (
            "((d.receipt_event_id IS NOT NULL AND d.receipt_event_id=i.event_id)"
            " OR (d.receipt_event_id IS NULL AND d.source_event_id IS NULL AND d.stamp=i.stamp"
            "     AND (SELECT count(*) FROM bot_inbox i2 WHERE i2.scope=i.scope AND i2.stamp=i.stamp)=1"
            "     AND NOT EXISTS (SELECT 1 FROM bot_delivery d2 WHERE d2.scope=d.scope AND d2.receipt_event_id=i.event_id)))"
            if "receipt_event_id" in cols else
            "(d.stamp=i.stamp AND (SELECT count(*) FROM bot_inbox i2 WHERE i2.scope=i.scope AND i2.stamp=i.stamp)=1)"
        )
        late = """OR EXISTS (SELECT 1 FROM desktop_echoes e
            WHERE e.scope=i.scope AND e.event_id=i.event_id)""" if "desktop_echoes" in tables else ""
        marks = ",".join("?" for _ in events)
        return {r[0] for r in db.execute(f"""
            SELECT i.event_id FROM bot_inbox i WHERE i.scope=? AND i.event_id IN ({marks})
            AND (EXISTS (SELECT 1 FROM bot_delivery d WHERE d.scope=i.scope AND {match_expr}
                         AND d.kind='reply' AND d.status='sent') {late})
        """, (_scope(gid), *events))}


def _stats(db, state):
    return dict(db.execute("""SELECT count(*) messages, min(stamp) first, max(stamp) last
        FROM bot_inbox WHERE scope=?""", (_scope(state["gid"]),)).fetchone())


def others(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_rooms'").fetchone():
        yield from db.execute("SELECT * FROM desktop_rooms")


def rooms(home, *, stats=True):
    with _open(home) as (db, state):
        if state:
            if not stats:
                return [dict(id=row["gid"], title=row["title"], members=0, messages=0, first=None, last=None)
                        for row in (state, *others(db))]
            return [dict(id=row["gid"], title=row["title"], members=0, **_stats(db, row))
                    for row in (state, *others(db))]
    return []


def room(home):
    with _open(home) as (db, state):
        if state:
            return dict(id=state["gid"], title=state["title"], members=0, **_stats(db, state))


def title(home, gid):
    if gid.startswith("local-"):
        with _open(home) as (db, state):
            if state:
                for row in (state, *others(db)):
                    if row["gid"] == gid:
                        return row["title"]


def status(home):
    with _open(home) as (db, state):
        if not state:
            return dict(bound=False)
        all_rows = [state, *others(db)]
        pending = sum(db.execute("SELECT count(*) FROM bot_inbox WHERE scope=? AND body<>''",
                                 (_scope(r["gid"]),)).fetchone()[0] for r in all_rows)
        return dict(bound=True, pending=pending, rooms=len(all_rows),
                    total_messages=sum(_stats(db, r)["messages"] for r in all_rows), checked=state["checked"], gaps=state["gaps"], unknown=state["unknown"],
                    visible=len(json.loads(state["cursor"])), **_stats(db, state))


_COLS = """SELECT rowid AS id,stamp AS timestamp,body AS content,
    CASE WHEN substr(sender,1,8)='display:' THEN substr(sender,9) ELSE '发送人未知' END AS sender_name,
    0 AS type, '' AS context, NULL AS similarity FROM bot_inbox WHERE scope=?"""


def lookup(home, gid, *, query=None, row_id=None):
    with _open(home) as (db, state):
        if not state or not any(r["gid"] == gid for r in (state, *others(db))):
            raise PermissionError
        scope = _scope(gid)
        if query is not None:
            return [dict(r) for r in db.execute(_COLS + """
                AND instr(lower(body), lower(?)) > 0 ORDER BY stamp DESC,rowid DESC LIMIT 12""",
                (scope, query))]
        if not db.execute(_COLS + " AND rowid=?", (scope, row_id)).fetchone():
            raise PermissionError
        before = db.execute(_COLS + " AND rowid<? ORDER BY rowid DESC LIMIT 6", (scope, row_id)).fetchall()
        after = db.execute(_COLS + " AND rowid>=? ORDER BY rowid LIMIT 7", (scope, row_id)).fetchall()
        return [dict(r) for r in [*reversed(before), *after]]
