"""Mac 正式消息按时间连续切段。复用未变的段，迟到消息只影响相邻区间。"""
from __future__ import annotations

from . import chunks, conversations, qdrant


def _bounds(db, gid, first, last):
    # 先沿时间线扩到自然断点。旧段可能跨越新间隔，必须把其两端一起纳入。
    gap = chunks._MAX_GAP
    while True:
        lo, hi = db.execute("""
            SELECT min(timestamp),max(timestamp) FROM messages
            WHERE account_id='main' AND group_id=? AND content<>'' AND left(message_id,8)<>'desktop:'
              AND (timestamp BETWEEN ? AND ? OR timestamp BETWEEN ? AND ?)""",
            (gid, first-gap, first, last, last+gap)).fetchone()
        if lo is not None and (lo < first or hi > last):
            first, last = min(first, lo), max(last, hi)
            continue
        lo, hi = db.execute("""
            SELECT min(a.timestamp),max(b.timestamp) FROM chunks c
            JOIN messages a ON a.id=c.first_id AND a.group_id=c.group_id AND a.account_id=c.account_id
            JOIN messages b ON b.id=c.last_id AND b.group_id=c.group_id AND b.account_id=c.account_id
            WHERE c.account_id='main' AND c.group_id=? AND left(a.message_id,8)<>'desktop:'
              AND a.timestamp<=? AND b.timestamp>=?""", (gid, last, first)).fetchone()
        if lo is None or (lo >= first and hi <= last):
            return first, last
        first, last = min(first, lo), max(last, hi)


def refresh(db, gid, stamps):
    stamps = sorted(set(stamps))
    changes, retired = [], []
    i = 0
    while i < len(stamps):
        j = i
        while j+1 < len(stamps) and stamps[j+1]-stamps[j] <= chunks._MAX_GAP:
            j += 1
        first, last = _bounds(db, gid, stamps[i], stamps[j])
        while i < len(stamps) and stamps[i] <= last:
            i += 1
        old = dict(db.execute("""
            SELECT c.fingerprint,c.id FROM chunks c JOIN messages m ON m.id=c.first_id
              AND m.group_id=c.group_id AND m.account_id=c.account_id
            WHERE c.account_id='main' AND c.group_id=? AND m.timestamp BETWEEN ? AND ?
              AND left(m.message_id,8)<>'desktop:'""", (gid, first, last)))
        rows = db.execute("""SELECT id,sender_name,timestamp,content FROM messages
            WHERE account_id='main' AND group_id=? AND timestamp BETWEEN ? AND ? AND content<>''
              AND left(message_id,8)<>'desktop:' ORDER BY timestamp,position,id""", (gid, first, last))
        changes.extend(chunks._store(db, ("main",gid), rows, old, gap=chunks._MAX_GAP))
        retired.extend(old.values())
    retire(db, gid, retired)
    return changes, retired


def retire(db, gid, ids):
    if ids:
        db.execute("DELETE FROM chunks WHERE account_id='main' AND group_id=? AND id=ANY(?::bigint[])", (gid, ids))
        db.execute("INSERT INTO conversation_retired SELECT unnest(?::bigint[]) ON CONFLICT DO NOTHING", (ids,))
        qdrant.sync_points(db)
