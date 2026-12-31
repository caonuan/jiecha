"""副号对话片段增量维护。生产由 relay 在写锁内提交，失败时保留旧片段和待办。"""

from __future__ import annotations

import time
from collections import defaultdict
from contextlib import closing

from . import chunks, inbox, models, postgres, qdrant, search

GAP = 300
DEFAULT_HOME = postgres.HOME


def echoes(events, home=None):
    home = DEFAULT_HOME if home is None else home
    groups = defaultdict(dict)
    for mid, gid, event in events:
        if gid and event:
            groups[gid][event] = mid
    blocked = set()
    for gid, by_event in groups.items():
        keys = list(by_event)
        for i in range(0, len(keys), 500):
            blocked.update(by_event[k] for k in inbox.reply_events(home, gid, keys[i : i + 500]))
    return blocked


def desktop_rows(db, group, first=0, last=2**63 - 1, *, home=None):
    records = db.execute(
        """
        SELECT m.id,m.sender_name,m.timestamp,m.content,e.local_gid,e.event_id
        FROM messages m LEFT JOIN desktop_events e ON e.message_row=m.id
        WHERE m.account_id='main' AND m.group_id=? AND left(m.message_id,8)='desktop:'
          AND m.timestamp BETWEEN ? AND ? AND m.content<>''
        ORDER BY m.timestamp,m.position,m.id
    """,
        (group, first, last),
    ).fetchall()
    blocked = echoes(((r[0], r[4], r[5]) for r in records), home=home)
    return [r[:4] for r in records if r[0] not in blocked]


def schedule(db, group, rows, now=None):
    now = int(time.time()) if now is None else now
    stamps = [r[2] for r in rows]
    size = sum(len((r[1][:32] + "：" + r[3]).encode()) + 1 for r in rows)
    # 上次提交向量并不封段。计入可续接的尾部，装满时马上刷新。
    tail = db.execute(
        """SELECT json_array_length(c.message_ids::json),octet_length(c.content)
        FROM chunks c JOIN messages m ON m.id=c.last_id
        WHERE c.account_id='main' AND c.group_id=? AND m.group_id=c.group_id
        AND left(m.message_id,8)='desktop:' AND m.timestamp BETWEEN ? AND ?
        ORDER BY m.timestamp DESC,m.position DESC,m.id DESC,c.id DESC LIMIT 1""",
        (group, min(stamps) - GAP, min(stamps)),
    ).fetchone() or (0, 0)
    db.execute(
        """INSERT INTO conversation_tails AS t VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(gid) DO UPDATE SET oldest=least(t.oldest,excluded.oldest),
        newest=greatest(t.newest,excluded.newest),touched=excluded.touched,
        amount=t.amount+?,bytes=t.bytes+?""",
        (group, min(stamps), max(stamps), now, now, len(rows) + tail[0], size + tail[1], len(rows), size),
    )


def due(db, now):
    return db.execute(
        """SELECT gid,oldest,newest FROM conversation_tails
        WHERE touched<=? OR started<=? OR amount>=? OR bytes>=? ORDER BY started,gid LIMIT 1""",
        (now - 15, now - 60, chunks._MAX_LINES, chunks._MAX_BYTES),
    ).fetchone()


def _bounds(db, group, first, last):
    # 只跨越可能与更新区间相连的消息。迟到或补图可能连接两个原先独立的段。
    while True:
        lo, hi = db.execute(
            """SELECT min(timestamp),max(timestamp) FROM messages
            WHERE account_id='main' AND group_id=? AND left(message_id,8)='desktop:' AND content<>''
              AND (timestamp BETWEEN ? AND ? OR timestamp BETWEEN ? AND ?)""",
            (group, first - GAP, first, last, last + GAP),
        ).fetchone()
        if (lo is None or lo >= first) and (hi is None or hi <= last):
            return first, last
        first, last = min(first, lo), max(last, hi)


def replace(db, group, first, last, *, home=None):
    first, last = _bounds(db, group, first, last)
    old = dict(
        db.execute(
            """SELECT c.fingerprint,c.id FROM chunks c JOIN messages m
        ON m.id=c.first_id AND m.account_id=c.account_id AND m.group_id=c.group_id
        WHERE c.account_id='main' AND c.group_id=? AND left(m.message_id,8)='desktop:'
        AND m.timestamp BETWEEN ? AND ?""",
            (group, first, last),
        )
    )
    rows = desktop_rows(db, group, first, last, home=home)
    new = chunks._store(db, ("main", group), rows, old, gap=GAP)
    retired = list(old.values())
    if retired:
        db.execute(
            "DELETE FROM chunks WHERE account_id='main' AND group_id=? AND id=ANY(?::bigint[])",
            (group, retired),
        )
    return new, retired


def _publish(db, new, retired, embed):
    # 先暂存并回读新点，PG 事务外的检索仍只认旧 ID。事务回滚时孤立点由日常核对清理。
    state = qdrant.state(db)
    remote = state and state["enabled"] and state["ready"]
    if remote:
        qdrant._ensure(state["secret"])
    for start in range(0, len(new), 16):
        ids = new[start : start + 16]
        rows = db.execute(
            "SELECT id,content FROM chunks WHERE id=ANY(?::bigint[]) ORDER BY id", (ids,)
        ).fetchall()
        vectors = search._vectors(embed, [r[1] for r in rows], qdrant.DIM)
        db.executemany(
            "INSERT INTO embeddings(chunk_id,model,vector) VALUES(?,?,?)",
            ((row[0], models.EMBED_MODEL, blob) for row, blob in zip(rows, vectors)),
        )
        if remote:
            batch = dict(qdrant._payloads(db, state["secret"], ids))
            if set(batch) != set(ids):
                raise qdrant.Unavailable("对话向量元数据缺失")
            qdrant._upsert(db, batch)
            points = qdrant.request("POST", "/points", dict(ids=ids, with_payload=["tag"], with_vector=False))
            if {p["id"]: p["payload"]["tag"] for p in points} != {k: v["tag"] for k, v in batch.items()}:
                raise qdrant.Unavailable("对话向量校验失败")
    if remote and (new or retired):
        db.execute("DELETE FROM qdrant_pending WHERE chunk_id=ANY(?::bigint[])", (new,))
        db.execute(
            """INSERT INTO conversation_retired SELECT unnest(?::bigint[])
                      ON CONFLICT DO NOTHING""",
            (retired,),
        )
        db.execute(
            """UPDATE qdrant_state SET points=(SELECT count(*) FROM embeddings e
            JOIN chunks c ON c.id=e.chunk_id JOIN groups g USING(account_id,group_id)
            WHERE e.model=? AND c.account_id='main' AND g.kind='group'
              AND NOT EXISTS(SELECT 1 FROM qdrant_pending p WHERE p.chunk_id=c.id)) WHERE id=1""",
            (models.EMBED_MODEL,),
        )


def cleanup(db):
    ids = [
        r[0]
        for r in db.execute("""SELECT chunk_id FROM conversation_retired
        WHERE NOT EXISTS (SELECT 1 FROM chunks WHERE id=chunk_id) LIMIT 512""")
    ]
    if not ids:
        return 0
    state = qdrant.state(db)
    if not state or not state["enabled"] or not state["ready"]:
        return 0
    qdrant._ensure(state["secret"])
    qdrant.request("POST", "/points/delete?wait=true", {"points": ids})
    if qdrant.request("POST", "/points", dict(ids=ids, with_payload=False, with_vector=False)):
        raise qdrant.Unavailable("旧对话向量仍在集合中")
    db.execute("DELETE FROM conversation_retired WHERE chunk_id=ANY(?::bigint[])", (ids,))
    qdrant.sync_points(db)
    return len(ids)


def refresh(db, item, embed=models.embed, *, home=None):
    group, first, last = item
    with db:
        new, retired = replace(db, group, first, last, home=home)
        if new or retired:
            _publish(db, new, retired, embed)
        db.execute("DELETE FROM conversation_tails WHERE gid=?", (group,))
    return len(new), len(retired)


def tick(home):
    from . import indexer, topics

    with closing(postgres.Archive()) as db:
        has_changes = bool(db.execute("SELECT 1 FROM conversation_changes LIMIT 1").fetchone())
        has_due = bool(due(db, int(time.time())))
        has_retired = bool(db.execute("SELECT 1 FROM conversation_retired LIMIT 1").fetchone())
        updated = 0
        if has_changes or has_due or has_retired:
            with indexer.writer_lock(home, wait=True, timeout=15):
                if has_changes:
                    updated = topics.update(db, home=home)
                item = due(db, int(time.time()))
                if item:
                    print("对话片段 新增/替换", *refresh(db, item, home=home), flush=True)
                cleanup(db)
        return updated >= 512 or bool(db.execute("SELECT 1 FROM conversation_tails LIMIT 1").fetchone())
