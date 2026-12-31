"""仅供本人在管理端浏览已归档的群消息。无需模型、向量库或桌面。"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing

from . import inbox, mac_media, media, media_store, postgres, settings, storage

PAGE = 40
KINDS = {"all": "", "text": "IN (0,25)", "image": "=1", "video": "=3",
         "other": "NOT IN (0,25,1,3)"}
FAILURES = {"TimeoutError", "RuntimeError", "ValueError", "FileNotFoundError", "PermissionError",
            "OSError", "invalid_ready", "out_of_view", "busy", "no_export", "copy_error",
            "storage_error", "FilteredMedia", "VisionTruncated", "CalledProcessError"}


def _filters(data):
    start, end = data["since"], data["until"]
    if not all(type(n) is int and 0 <= n < 2**40 for n in (start, end)) or (end and end <= start):
        raise ValueError
    query, cursor = data["query"], data["cursor"]
    if not isinstance(query, str) or len(query) > 240 or "\0" in query:
        raise ValueError
    if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 3
                               or not all(type(n) is int and 0 <= n < 2**63 for n in cursor)):
        raise ValueError
    if data["source"] not in ("main", "desktop", "all") or data["kind"] not in KINDS:
        raise ValueError


def _decorate(home, events, groups, mapping):
    with inbox._open(home) as (queue, state):
        if not state:
            return
        grouped = {g["id"]: g for g in groups}
        for room in (state, *inbox.others(queue)):
            target = grouped.get(mapping.get(room["gid"]))
            if target and "gaps" in room.keys():
                target.update(gaps=room["gaps"], checked=room["checked"])
        has_media = media.exists(queue)
        for local, by_id in events.items():
            for event in inbox.reply_events(home, local, list(by_id)):
                by_id[event]["assistant"] = True
            if not has_media:
                continue
            marks = ",".join("?" for _ in by_id)
            for event, kind, status, size, attempts, detail, sha in queue.execute(f"""
                SELECT event_id,kind,status,bytes,attempts,detail,sha FROM desktop_media
                WHERE scope=? AND local_gid=? AND event_id IN ({marks})
            """, (inbox._scope(local), local, *by_id)):
                if media.TYPES.get(kind) == by_id[event]["type"]:
                    by_id[event]["media"] = dict(status=status, size=size, attempts=attempts,
                                                 available=media_store.present(home, sha, size),
                                                 error=detail if detail in FAILURES else None)


def original(home, gid, aliases, mid):
    """逐次由消息行反查本群事件，不接受客户端提供的文件名、摘要或路径。"""
    path = home / "archive.sqlite3"
    if path.is_symlink() or not storage.exists(path):
        raise PermissionError
    with closing(storage.readonly(path)) as db:
        if isinstance(db, postgres.Archive):
            row = db.execute("""SELECT m.id,m.group_id,m.message_id,m.type FROM messages m
                JOIN groups g USING(account_id,group_id) WHERE m.account_id='main' AND g.kind='group'
                AND m.id=? AND m.group_id=? AND m.type IN (1,3)""", (mid, gid)).fetchone()
            if row and (asset := mac_media.lookup(home, [row]).get(mid)):
                return asset
        if not isinstance(db, postgres.Archive) and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='desktop_events'").fetchone():
            raise PermissionError
        row = db.execute("""
            SELECT e.local_gid,e.event_id,m.group_id,m.type FROM messages m
            JOIN groups g USING(account_id,group_id)
            JOIN desktop_events e ON e.message_row=m.id
            JOIN desktop_groups d ON d.local_gid=e.local_gid
            WHERE m.account_id='main' AND g.kind='group' AND m.id=? AND m.type IN (1,3)
              AND m.group_id=coalesce(d.main_gid,d.local_gid)
        """, (mid,)).fetchone()
        if not row or row[2] not in (gid, *aliases):
            raise PermissionError
        local, event, actual, typ = row
        if actual != gid:
            from .relay import homepage_links
            if homepage_links(db).get(actual) != gid:
                raise PermissionError
    with inbox._open(home) as (queue, state):
        if not state or not media.exists(queue):
            raise PermissionError
        job = queue.execute("""SELECT kind,sha,bytes FROM desktop_media
            WHERE scope=? AND local_gid=? AND event_id=?""", (inbox._scope(local), local, event)).fetchone()
        if not job or media.TYPES.get(job[0]) != typ or not media_store.present(home, job[1], job[2]):
            raise PermissionError
        return dict(kind=job[0], sha=job[1], size=job[2])


def listing(home, rooms, mapping, group, data):
    _filters(data)
    archive = home / "archive.sqlite3"
    if archive.is_symlink():
        raise PermissionError
    if not mapping or not storage.exists(archive):
        return dict(groups=[], items=[], next=None)
    with closing(storage.readonly(archive)) as db:
        db.execute("BEGIN")
        result, events = _page(db, rooms, mapping, group, data)
        if isinstance(db, postgres.Archive):
            ids = [item["id"] for item in result["items"] if item["type"] in (1, 3)]
            rows = db.execute("""SELECT id,group_id,message_id,type FROM messages
                WHERE account_id='main' AND id=ANY(?::bigint[])""", (ids,)).fetchall() if ids else []
            assets = mac_media.lookup(home, rows)
            states = mac_media.statuses(home, rows)
    if data["source"] != "main" or events:
        _decorate(home, events, result["groups"], mapping)
    if isinstance(db, postgres.Archive):
        for item in result["items"]:
            asset = assets.get(item["id"])
            state = states.get(item["id"])
            if not state and not asset:
                continue
            job = item.setdefault("media", dict(status="pending", attempts=0, error=None,
                                                 available=False, size=None))
            if state:
                _, status, attempts, detail, variant = state
                if status == "published" or (job["status"] != "published" and
                                             (variant == "full" or not job["available"])):
                    job.update(status="unavailable" if status == "preserved" else status,
                               attempts=attempts, error=detail if detail in FAILURES else None)
            if asset:
                job.update(size=asset["size"], available=True)
    return result


def _page(db, rooms, mapping, group, data):
    source, kind = data["source"], data["kind"]
    pg = isinstance(db, postgres.Archive)
    has_events = pg or db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_events'").fetchone()
    base = """ FROM messages m JOIN groups g USING(account_id,group_id) """
    if has_events:
        base += ("JOIN" if source == "desktop" else "LEFT JOIN") + """
            desktop_events e ON e.message_row=m.id
            LEFT JOIN desktop_groups d ON d.local_gid=e.local_gid """
    else:
        base += """LEFT JOIN (SELECT NULL AS event_id,NULL AS local_gid,0 AS provisional) e ON 1=0 """
    params = [gid for gid in mapping if source != "main" or not gid.startswith("local-")]
    if not params:
        return dict(groups=[], items=[], next=None), {}
    base += "WHERE m.account_id='main' AND g.kind='group' AND m.group_id IN (" + ",".join("?" for _ in params) + ")"
    if has_events:
        base += " AND (e.event_id IS NULL OR m.group_id=coalesce(d.main_gid,d.local_gid))"
    if source == "desktop":
        base += " AND e.event_id IS NOT NULL"
    elif source == "main" and has_events:
        base += " AND NOT EXISTS (SELECT 1 FROM desktop_events x WHERE x.message_row=m.id AND x.provisional)"
    for field, op in (("since", ">="), ("until", "<")):
        if data[field]:
            base += " AND m.timestamp" + op + "?"
            params.append(data[field])
    if term := data["query"].strip():
        fn = "strpos" if pg else "instr"
        base += f" AND ({fn}(lower(m.content),lower(?))>0 OR {fn}(lower(m.sender_name),lower(?))>0)"
        params.extend([term, term])

    # 桌面最早只记录了下载标签。只在本人浏览时标注，保留群聊原文和实际采集状态。
    type_expr = "m.type"
    if pg and source != "main" and settings.LEGACY_VIDEO_BEFORE:
        type_expr = """CASE WHEN e.provisional AND m.type=0 AND m.timestamp<%d
            AND m.content ~ '^Video Download[0-9]{1,3}:[0-5][0-9]$' THEN 3 ELSE m.type END""" % int(settings.LEGACY_VIDEO_BEFORE)
    # 群列表的统计随来源、关键词和日期联动。仅本人管理端允许跨群汇总。
    stats = {}
    for gid, typ, count, first, last in db.execute(
            f"SELECT m.group_id,{type_expr},count(*),min(m.timestamp),max(m.timestamp)" + base +
            " GROUP BY 1,2", params):
        key = mapping[gid]
        item = stats.setdefault(key, dict(id=key, title=rooms[key]["title"], first=first, last=last,
                                          counts=dict.fromkeys(KINDS, 0)))
        category = {0: "text", 25: "text", 1: "image", 3: "video"}.get(typ, "other")
        if kind in ("all", category):
            if item["counts"][kind]:
                first, last = min(item["first"], first), max(item["last"], last)
            item.update(first=first, last=last)
        item["counts"]["all"] += count
        item["counts"][category] += count
    if group != "*":
        ids = [key for key, target in mapping.items() if target == group]
        base += " AND m.group_id IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    if kind != "all":
        base += f" AND ({type_expr}) " + KINDS[kind]
    if data["cursor"]:
        base += " AND (m.timestamp,m.position,m.id)<(?,?,?)"
        params.extend(data["cursor"])
    rows = db.execute(f"""SELECT m.id,m.timestamp,m.position,m.group_id,m.sender_name,{type_expr} AS type,
                    m.type AS stored_type,
                    substr(m.content,1,2000) AS content,length(m.content)>2000 AS truncated,
                    e.local_gid,e.event_id,e.provisional""" + base +
                    " ORDER BY m.timestamp DESC,m.position DESC,m.id DESC LIMIT ?", (*params, PAGE + 1)).fetchall()
    items, events = [], defaultdict(dict)
    for row in rows[:PAGE]:
        item = dict(row)
        local, event = item.pop("local_gid"), item.pop("event_id")
        item.pop("position")
        if item.pop("stored_type") != item["type"]:
            item["legacy_video"] = True
        item["group_id"] = mapping[row["group_id"]]
        item["source"] = "desktop" if item.pop("provisional") else "both" if event else "main"
        if event:
            events[local][event] = item
        items.append(item)
    cursor = [rows[PAGE-1][key] for key in ("timestamp", "position", "id")] if len(rows) > PAGE else None
    return dict(groups=sorted(stats.values(), key=lambda r: (not r["counts"][kind], -r["last"], r["id"])), items=items, next=cursor), events
