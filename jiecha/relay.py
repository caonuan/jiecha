"""副号只写当前群。SQLite 中的正文是待提交队列，PostgreSQL 是唯一检索档案。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing

from . import chunks, conversations, inbox, indexer, media, models, postgres as pg, qdrant


def canonical(home, gid):
    if not gid.startswith("local-") or not pg.active(home / "archive.sqlite3"):
        return gid
    with closing(pg.Archive(readonly=True)) as db:
        row = db.execute("SELECT main_gid FROM desktop_groups WHERE local_gid=?", (gid,)).fetchone()
        return row[0] if row and row[0] else gid


def _pins():
    # 区分未配置（文件不存在 -> {}）与读取/解析失败（None）。损坏时拒绝新建并群与临时借读。
    path = pg.CONFIG / "verified-groups.json"
    if not path.exists():
        return {}
    try:
        pins = json.loads(path.read_text())
        return pins if isinstance(pins, dict) else None
    except (ValueError, OSError):
        return None


def _verified(local, gid, title):
    pins = _pins()
    return isinstance(pins, dict) and pins.get(local) == hashlib.sha256((gid + "\0" + title).encode()).hexdigest()


def homepage_links(db):
    """本人工作台的副号 ID → 主号 ID。仅对实际监听归档做一对一匹配，不能用于群内发言。"""
    if not isinstance(db, pg.Archive):
        return {}
    rows = db.execute("""
        WITH titles AS (
            SELECT group_name,min(group_id) AS gid FROM groups
            WHERE account_id='main' AND kind='group' AND left(group_id,6)<>'local-'
            GROUP BY group_name HAVING count(*)=1
        )
        SELECT d.local_gid,coalesce(d.main_gid,t.gid), d.title, d.main_gid
        FROM desktop_groups d
        LEFT JOIN titles t ON t.group_name=d.title
        LEFT JOIN groups g ON g.account_id='main' AND g.group_id=d.local_gid AND g.kind='group'
        WHERE d.main_gid IS NOT NULL OR (
            g.group_name=d.title AND trim(d.title)<>'' AND t.gid IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM desktop_groups other WHERE other.local_gid<>d.local_gid
                            AND (other.title=d.title OR other.main_gid=t.gid))
        )
    """)
    return {local: gid for local, gid, title, formal in rows if formal or _verified(local, gid, title)}


def _normal(body):
    # 兼容微信 @ 空白和换行格式。不能模糊匹配相似语义或去掉标点。
    return body.replace("\r\n", "\n").replace("\u2005", " ").replace("\xa0", " ").strip()


def _learn_displays(db, local, group):
    """主副号确认同群后，才用原文和时间核对发言人。"""
    # 同一原文在时间窗口内有多个候选或出现复读时不能作为证据。副号消息仍保留原文，
    # 主号正式消息使用独立平台编号。两条不同长句须来自不同秒、同一成员；归一化微信 @ 空白与换行。
    result = db.execute("""
        WITH pairs AS (
            SELECT p.id,p.sender_name AS label,
                   trim(replace(replace(replace(p.content, ?, ?), ?, ?), ?, ?)) AS norm_body,
                   p.timestamp,m.sender_id,
                   count(*) OVER (PARTITION BY p.id) AS choices,
                   count(*) OVER (PARTITION BY m.id) AS copies
            FROM desktop_events e JOIN messages p ON e.message_row=p.id
            JOIN messages m ON m.account_id='main' AND m.group_id=p.group_id
                AND m.timestamp BETWEEN p.timestamp-10 AND p.timestamp+10
                AND m.type IN (0,25)
                AND trim(replace(replace(replace(m.content, ?, ?), ?, ?), ?, ?))
                  = trim(replace(replace(replace(p.content, ?, ?), ?, ?), ?, ?))
                AND m.sender_id NOT IN ('UNKNOWN','SYSTEM')
            WHERE e.local_gid=? AND e.provisional AND p.account_id='main' AND p.group_id=?
                AND length(trim(p.content))>=8 AND length(trim(p.sender_name))>=1
                AND trim(p.sender_name) NOT IN ('发送人未知','UNKNOWN','SYSTEM')
                AND NOT EXISTS (SELECT 1 FROM desktop_events used WHERE used.message_row=m.id)
        ), verified AS (
            SELECT label,min(sender_id) AS sid,min(timestamp) AS first_seen,max(timestamp) AS last_seen
            FROM pairs GROUP BY label
            HAVING count(DISTINCT sender_id)=1 AND max(choices)=1 AND max(copies)=1
                AND count(DISTINCT norm_body)>=2 AND min(timestamp)<max(timestamp)
        )
        INSERT INTO aliases(account_id,group_id,sender_id,kind,name,first_seen,last_seen)
        SELECT 'main',b.group_id,b.sender_id,'desktop',v.label,v.first_seen,v.last_seen
        FROM verified v JOIN members b ON b.account_id='main' AND b.group_id=? AND b.sender_id=v.sid
        WHERE NOT EXISTS (SELECT 1 FROM members m WHERE m.account_id='main' AND m.group_id=b.group_id
                          AND v.label IN (m.account_name,m.group_nickname))
          AND NOT EXISTS (SELECT 1 FROM aliases a WHERE a.account_id='main' AND a.group_id=b.group_id
                          AND a.name=v.label)
          AND NOT EXISTS (SELECT 1 FROM alias_reviews a WHERE a.group_id=b.group_id AND a.name=v.label)
        ON CONFLICT DO NOTHING
    """, (
        "\r\n", "\n", "\u2005", " ", "\xa0", " ",
        "\r\n", "\n", "\u2005", " ", "\xa0", " ",
        "\r\n", "\n", "\u2005", " ", "\xa0", " ",
        local, group, group,
    ))
    return result.rowcount


def _pairs(db, local, target, *, after=0, linked=True):
    """按时间和原文查正式记录，已认领的微信消息不能第二次认领。"""
    rows = db.execute("""
        SELECT p.id,p.timestamp,p.sender_name,p.content,m.id,m.timestamp,m.sender_id,
               m.content,m.account_name,m.group_nickname
        FROM desktop_events e JOIN messages p ON p.id=e.message_row
        JOIN messages m ON m.account_id='main' AND m.group_id=?
          AND m.timestamp BETWEEN p.timestamp-90 AND p.timestamp+90 AND m.type IN (0,25)
        WHERE e.local_gid=? AND e.provisional AND p.id>?
          AND NOT EXISTS (SELECT 1 FROM desktop_events used WHERE used.message_row=m.id)
        ORDER BY p.timestamp,p.id,m.timestamp,m.position,m.id
    """, (target, local, after))
    aliases, candidates = {}, {}
    for pid, ts, name, body, mid, stamp, sid, content, account, nick in rows:
        if _normal(content) != _normal(body):
            continue
        if len(body.strip()) < 4 and abs(ts-stamp) > 10:
            continue
        if name == "发送人未知":
            if abs(ts-stamp) > 3 or len(body.strip()) < 6:
                continue
        elif name not in (account, nick):
            if sid not in aliases:
                aliases[sid] = {r[0] for r in db.execute("""
                    WITH names AS (
                        SELECT name,sender_id FROM aliases WHERE account_id='main' AND group_id=?
                            AND (kind<>'desktop' OR ?)
                        UNION SELECT r.name,p.sender_id FROM alias_reviews r JOIN people p USING(person_id)
                            WHERE p.account_id='main' AND r.group_id=? AND r.accepted=1 AND ?
                    )
                    SELECT name FROM names GROUP BY name
                    HAVING count(DISTINCT sender_id)=1 AND min(sender_id)=?
                """, (target, linked, target, linked, sid))}
            if name not in aliases[sid]:
                continue
        candidates.setdefault(pid, []).append((abs(ts-stamp), mid, sid, _normal(body)))
    # 优先时间最近的一对。同名多人无法区分时不猜。重复发言按出现次数逐条消耗。
    used = set()
    options = []
    for pid, matches in candidates.items():
        if len({m[2] for m in matches}) == 1:
            for distance, mid, _, text in matches:
                options.append((distance, pid, mid, text))
    for distance, pid, mid, text in sorted(options):
        if pid not in used and mid not in used:
            used.update((pid, mid))
            yield pid, mid, text, distance


def _candidate(db, title):
    names = db.execute("""
        SELECT group_id FROM groups WHERE account_id='main' AND kind='group'
        AND group_name=? AND left(group_id,6)<>'local-' LIMIT 2
    """, (title,)).fetchall()
    if len(names) != 1:
        return None
    gid = names[0][0]
    if db.execute("SELECT 1 FROM desktop_groups WHERE main_gid=?", (gid,)).fetchone():
        return None
    return gid


def _pending_displays(home, local, title, nickname):
    """只读监听器已提交的本群显示名。新群可能还没有 desktop_groups 行。"""
    with inbox._open(home) as (queue, state):
        if not state:
            return None
        bindings = queue.execute("""
            SELECT gid,title,nickname FROM desktop_listener JOIN desktop_live USING(gid,title)
            WHERE gid=? OR title=?
            UNION ALL SELECT gid,title,nickname FROM desktop_rooms WHERE gid=? OR title=?
        """, (local, title, local, title)).fetchall()
        if len(bindings) != 1 or tuple(bindings[0]) != (local, title, nickname):
            return None
        return [sender.removeprefix("display:") for sender, in queue.execute("""
            SELECT DISTINCT sender FROM bot_inbox WHERE scope=? AND body<>''
            AND substr(sender,1,8)='display:' LIMIT 128
        """, (inbox._scope(local),))]


def resolve_reply_group(db, local, title, nickname, *, home=None, info=None):
    """仅给当前回复借读历史。原文对账前不迁移记录、不写绑定。"""
    if not local.startswith("local-") or not title or not title.strip():
        return local
    # 先读队列再读 PG。relay 在 PG 提交后才清队列，交接时同一人出现两次按 sid 去重。
    pending = _pending_displays(home, local, title, nickname) if home else []
    if pending is None:
        return local
    row = db.execute("SELECT title,main_gid FROM desktop_groups WHERE local_gid=?", (local,)).fetchone()
    if (not row and not pending) or (row and row[0] != title):
        return local
    if row and row[1]:
        return row[1]
    gid = _candidate(db, title)
    if not gid or db.execute("SELECT 1 FROM desktop_groups WHERE title=? AND local_gid<>?",
                             (title, local)).fetchone():
        return local
    # 只相信桌面记录的发言人，正文、@、手填外号和助手自己的气泡均不能作为群身份依据。
    matched = db.execute("""
        WITH labels AS (
            SELECT m.sender_id,n.label FROM members m,
                LATERAL (VALUES (m.account_name),(m.group_nickname)) n(label)
            WHERE m.account_id='main' AND m.group_id=?
        ), unique_names AS (
            SELECT label,min(sender_id) AS sid FROM labels
            WHERE length(trim(label))>=2 AND label NOT IN (?, '发送人未知')
            GROUP BY label HAVING count(DISTINCT sender_id)=1
        ), displays AS (
            SELECT m.sender_name AS label FROM desktop_events e
            JOIN messages m ON m.id=e.message_row
            WHERE e.local_gid=? AND e.provisional AND m.account_id='main' AND m.group_id=?
            UNION ALL SELECT unnest(?::text[])
        )
        SELECT DISTINCT n.sid FROM displays JOIN unique_names n USING(label)
        LIMIT 2
    """, (gid, nickname, local, local, pending)).fetchall()
    if info is not None:
        info.update(pending_displays=len(pending), matched_speakers=len(matched))
    # 显示名不能证明两个群相同。再核对本人固定的群 ID 对和完整标题。
    return gid if len(matched) == 2 and _verified(local, gid, title) else local


def reply_group(home, local, title, nickname, *, info=None):
    if not local.startswith("local-") or not pg.active(home / "archive.sqlite3"):
        return local
    with closing(pg.Archive(readonly=True)) as db:
        return resolve_reply_group(db, local, title, nickname, home=home, info=info)


def _identify(db, local, title):
    gid = _candidate(db, title)
    pins = _pins()
    if not gid or not isinstance(pins, dict) or (local in pins and not _verified(local, gid, title)):
        return None
    evidence = {text for _, _, text, skew in _pairs(db, local, gid, linked=False)
                if len(text) >= 4 and skew <= 10}
    return gid if len(evidence) >= 2 else None


def _media_pairs(db,local,target,after):
    # 主号的 ChatLab 图片通常正文为空，视频只有占位。绝不用占位去识别陌生群。
    # 已对账的群内只接受同类型、同名、短时间内双向唯一的一对，不按距离抢配连发图片。
    return db.execute("""
        WITH candidates AS (
          SELECT p.id AS pid,m.id AS mid,p.content AS body,
                 count(*) OVER(PARTITION BY p.id) AS originals,
                 count(*) OVER(PARTITION BY m.id) AS copies
            FROM desktop_events e JOIN messages p ON e.message_row=p.id
            JOIN messages m ON m.account_id='main' AND m.group_id=? AND m.type=p.type
              AND m.timestamp BETWEEN p.timestamp-8 AND p.timestamp+8 AND m.sender_id<>'UNKNOWN'
              AND p.sender_name IN (m.sender_name,m.account_name,m.group_nickname)
            WHERE e.local_gid=? AND e.provisional AND p.account_id='main' AND p.group_id=?
              AND p.type IN (1,3) AND p.sender_name NOT IN ('','发送人未知')
              AND NOT EXISTS (SELECT 1 FROM desktop_events done WHERE done.message_row=m.id)
        ) SELECT pid,mid,body,0 FROM candidates WHERE pid>? AND originals=1 AND copies=1
    """,(target,local,target,after)).fetchall()


def reconcile(db, dirty, *, only=None, after=0, home=None):
    """调用方持有 writer.lock 和同一 PostgreSQL 事务。正式快照优先，缺席绝不视为删除。"""
    for local, title, gid in db.execute("SELECT local_gid,title,main_gid FROM desktop_groups"):
        if only and only != local:
            continue
        if not gid:
            gid = _identify(db, local, title)
            if not gid:
                continue
            db.execute("UPDATE desktop_groups SET main_gid=? WHERE local_gid=?", (gid, local))
            db.execute("UPDATE messages SET group_id=? WHERE account_id='main' AND group_id=?",
                       (gid, local))
            chunks.rebuild(db, "main", local, home=home)
            db.execute("DELETE FROM groups WHERE account_id='main' AND group_id=?", (local,))
            dirty.add(gid)
            db.execute("UPDATE qdrant_state SET ready=0")
        elif not only and gid not in dirty:
            continue
        if gid in dirty:
            _learn_displays(db, local, gid)
        lower=0 if gid in dirty else after
        pairs=list(_pairs(db,local,gid,after=lower))
        if _verified(local, gid, title):
            from . import quote_sync
            # 已由旧路径精确命中的行不二次认领。
            reserved = {v for pair in pairs for v in pair[:2]}
            pairs.extend(pair for pair in quote_sync.pairs(db, local, gid, title, after=lower)
                         if not reserved.intersection(pair[:2]))
        for pid,mid,body,skew in _media_pairs(db,local,gid,lower):
            if body:
                db.execute("UPDATE messages SET content=? WHERE id=? AND content IN ('','[图片]','[视频]')",
                           (body,mid))
            pairs.append((pid,mid,body,skew))
        claim_pairs(db, gid, pairs)


def claim_pairs(db, gid, pairs):
    """调用方持有写锁并已核实双向唯一匹配。在原事务内迁移回执和引用。"""
    for pid, mid, _, _ in pairs:
        db.execute("UPDATE desktop_events SET message_row=?, provisional=false WHERE message_row=?",
                   (mid, pid))
        # 原消息被主号认领后，仍在等待主号同步的副号回复需改指正式消息。
        db.execute("""UPDATE messages SET reply_to=(SELECT message_id FROM messages WHERE id=?)
            WHERE account_id='main' AND group_id=?
              AND reply_to=(SELECT message_id FROM messages WHERE id=?)""", (mid, gid, pid))
        db.execute("DELETE FROM messages WHERE id=?", (pid,))


def transfer(db, local, title, batch, *, replies=None, kinds=None, defer=False, home=None):
    """重复提交同一批事件（包括 PG 提交后本机断电）不会重建已认领的消息。"""
    with db:
        db.execute("INSERT INTO accounts(account_id) VALUES('main') ON CONFLICT DO NOTHING")
        db.execute("INSERT INTO desktop_groups(local_gid,title) VALUES(?,?) ON CONFLICT DO NOTHING",
                   (local, title))
        name, target = db.execute("SELECT title,main_gid FROM desktop_groups WHERE local_gid=?",
                                  (local,)).fetchone()
        if name != title:
            raise PermissionError
        gid = target or local
        if not target:
            db.execute("""INSERT INTO groups VALUES('main',?,?,'group',?) ON CONFLICT DO NOTHING""",
                       (local, title, int(time.time())))
        added = []
        for pos, event, sender, body, stamp in batch:
            if db.execute("SELECT 1 FROM desktop_events WHERE local_gid=? AND event_id=?",
                          (local, event)).fetchone():
                continue
            name = sender.removeprefix("display:") if sender.startswith("display:") else "发送人未知"
            key = "desktop:" + local + ":" + event
            parent = None
            if replies and event in replies:
                parent = db.execute("""SELECT m.message_id FROM desktop_events e
                    JOIN messages m ON m.id=e.message_row WHERE e.local_gid=? AND e.event_id=?
                    AND m.account_id='main' AND m.group_id=?""", (local, replies[event], gid)).fetchone()
            medium = (kinds or {}).get(event)
            if medium not in media.TYPES:
                medium = None
            msg_type = media.TYPES[medium] if medium else 25 if parent else 0
            mid = db.execute("""
                INSERT INTO messages(account_id,group_id,message_id,sender_id,sender_name,
                    account_name,group_nickname,timestamp,type,content,position,observed_at,reply_to)
                VALUES('main',?,?,'UNKNOWN',?,'','',?,?,?,?,?,?) RETURNING id
            """, (gid, key, name, int(stamp), msg_type, "" if medium else body, pos, int(time.time()),
                  parent[0] if parent else None)).fetchone()[0]
            db.execute("INSERT INTO desktop_events VALUES(?,?,?,true)", (local, event, mid))
            added.append(mid)
        if added:
            dirty = set()
            reconcile(db, dirty, only=local, after=added[0]-1, home=home)
            if dirty:
                chunks.rebuild(db, "main", dirty.pop(), home=home)
            else:
                chunks.append(db, gid, db.execute("""
                    SELECT id,sender_name,timestamp,content FROM messages
                    WHERE account_id='main' AND group_id=? AND id>=? ORDER BY timestamp,position,id
                """, (gid, added[0])), defer=defer, home=home)
        return len(added)


def waiting(queue):
    # 每轮重读绑定，运行中首次发现的群不必重启归档进程。
    targets = queue.execute("SELECT gid,title FROM desktop_listener UNION ALL SELECT gid,title FROM desktop_rooms")
    return [(gid, title) for gid, title in targets if queue.execute(
        "SELECT 1 FROM bot_inbox WHERE scope=? AND body<>'' LIMIT 1", (inbox._scope(gid),)).fetchone()]


def drain(home, queue, db):
    return sum(_drain_room(home, queue, db, gid, title) for gid, title in waiting(queue))


def _drain_room(home, queue, db, gid, title):
    scope = inbox._scope(gid)
    batch = queue.execute("""SELECT rowid,event_id,sender,body,stamp FROM bot_inbox
        WHERE scope=? AND body<>'' ORDER BY rowid LIMIT 128""", (scope,)).fetchall()
    if not batch:
        return 0
    replies = dict(queue.execute("""SELECT r.event_id,r.source_event FROM desktop_replies r
        JOIN bot_inbox i USING(scope,event_id) WHERE r.scope=? AND i.rowid BETWEEN ? AND ?""",
        (scope, batch[0][0], batch[-1][0])))
    kinds = {}
    if media.exists(queue):
        invalid_media = []
        for ev_id, kind in queue.execute("""SELECT j.event_id,j.kind FROM desktop_media j
            JOIN bot_inbox i USING(scope,event_id)
            WHERE j.scope=? AND j.local_gid=? AND j.status<>'failed' AND i.rowid BETWEEN ? AND ?""",
            (scope, gid, batch[0][0], batch[-1][0])).fetchall():
            if kind in media.TYPES:
                kinds[ev_id] = kind
            else:
                invalid_media.append((scope, ev_id, gid))
        if invalid_media:
            with queue:
                queue.executemany(
                    """UPDATE desktop_media SET status='failed',summary=NULL,detail='invalid_kind'
                       WHERE scope=? AND event_id=? AND local_gid=?""",
                    invalid_media,
                )
            print("归档隔离异常媒体类型", len(invalid_media), flush=True)
    with indexer.writer_lock(home):
        transfer(db, gid, title, batch, replies=replies, kinds=kinds, defer=home == pg.HOME, home=home)
    with queue:
        queue.executemany("UPDATE bot_inbox SET body='',sender='' WHERE scope=? AND event_id=?",
                          ((scope, row[1]) for row in batch))
    return len(batch)


def needs_index(db):
    state = qdrant.state(db)
    if state and state["enabled"]:
        if not state["ready"] or db.execute("SELECT 1 FROM qdrant_pending LIMIT 1").fetchone():
            return True
    return bool(db.execute("""
        SELECT 1 FROM chunks c WHERE c.account_id='main' AND NOT EXISTS(
            SELECT 1 FROM embeddings e WHERE e.chunk_id=c.id AND e.model=?
        ) LIMIT 1
    """, (models.EMBED_MODEL,)).fetchone())


def run(home=pg.HOME):
    os.umask(0o077)
    if not pg.active(home / "archive.sqlite3"):
        raise RuntimeError("副号归档要求 PostgreSQL")
    with closing(sqlite3.connect((home / "secondary.sqlite3").as_uri()+"?mode=rw", uri=True,
                                 timeout=10)) as queue:
        queue.execute("PRAGMA journal_mode=WAL")
        queue.execute("PRAGMA synchronous=NORMAL")
        queue.execute("PRAGMA busy_timeout=8000")
        queue.execute("PRAGMA trusted_schema=OFF")
        queue.execute("""CREATE INDEX IF NOT EXISTS bot_pending ON bot_inbox(scope)
            WHERE body<>''""")
        # 六阶段各自独立调度、独立异常隔离与指数退避，配合有界写锁，避免任一阶段阻塞或拖慢其他阶段。
        stages = ("drain", "media", "conv", "memory", "knowledge", "index")
        fails = {k: 0 for k in stages}
        next_run = {k: 0.0 for k in stages}

        def run_stage(name, fn, *, success_interval=0.0):
            now = time.monotonic()
            if now < next_run[name]:
                return None
            try:
                res = fn()
                fails[name] = 0
                if success_interval > 0:
                    next_run[name] = time.monotonic() + success_interval
                return res
            except Exception as exc:
                fails[name] += 1
                backoff = min(60, 2 ** min(fails[name], 6))
                next_run[name] = time.monotonic() + backoff
                print("归档阶段待重试", name, type(exc).__name__, f"backoff={backoff}s", flush=True)
                return None

        while True:
            def _do_drain():
                if waiting(queue):
                    with closing(pg.Archive()) as db:
                        count = drain(home, queue, db)
                    if count:
                        print("归档事件", count, flush=True)
                        # 有新事件写入时立即唤醒下游会话与向量索引（不覆盖正处退避中的失败阶段）。
                        for target in ("conv", "memory", "index"):
                            if fails[target] == 0:
                                next_run[target] = 0.0

            def _do_media():
                if media.exists(queue) and queue.execute(
                        "SELECT 1 FROM desktop_media WHERE status='ready' LIMIT 1").fetchone():
                    with indexer.writer_lock(home, wait=True, timeout=5), closing(pg.Archive()) as db:
                        count = media.publish(db, queue, defer=home == pg.HOME, home=home)
                    if count:
                        print("媒体归档", count, flush=True)
                        if fails["index"] == 0:
                            next_run["index"] = 0.0

            def _do_conv():
                busy = conversations.tick(home)
                next_run["conv"] = time.monotonic() + (1 if busy else 60)

            def _do_memory():
                from . import memory
                with closing(pg.Archive(readonly=True)) as db:
                    memory.sync(home, db)

            def _do_knowledge():
                from . import group_knowledge
                with closing(pg.Archive(readonly=True)) as db:
                    res = group_knowledge.sync(home, db)
                if res.get("jargon") or res.get("events") or res.get("roster"):
                    print(
                        "群知识沉淀",
                        f"groups={res['groups']}",
                        f"jargon={res['jargon']}",
                        f"events={res['events']}",
                        f"roster={res.get('roster', 0)}",
                        flush=True,
                    )

            def _do_index():
                with closing(pg.Archive(readonly=True)) as db:
                    pending = needs_index(db)
                if pending:
                    result = indexer.run_index(home, incremental=True)
                    print("新增向量", result["indexed"], flush=True)

            run_stage("drain", _do_drain)
            run_stage("media", _do_media)
            run_stage("conv", _do_conv)
            run_stage("memory", _do_memory, success_interval=60.0)
            run_stage("knowledge", _do_knowledge, success_interval=180.0)
            run_stage("index", _do_index, success_interval=60.0)
            time.sleep(1)


if __name__ == "__main__":
    run()
