"""在已核验的本群内为本轮选择媒体。群友引文中的 Image/Video 不是微信原始消息 ID。"""
from __future__ import annotations

import json
import re
import time

from . import autonomous, inbox, mac_media, media, models, safety, search


_MEDIA_HINT = re.compile(
    r"图片|照片|截图|表情包?|视频|录屏|录像|画面|拍的|拍了|看见|看到|长啥样|长什么样|"
    r"什么颜色|什么品种|听一下|语音|音轨|录音|里面说|上面写|那张图|这张图|那个图|这个图"
)
_POINTING = re.compile(r"^(?:你(?:们)?看|你觉得|你说)?(?:这[个张段幅]|这个梗|这玩意儿?|这)?"
                       r"(?:好不好笑|好笑吗|搞笑吗|看得清吗|是什么梗|啥梗|能看懂吗|有多离谱)[啊呀嘛呢？?。！! ]*$")


def accepts_attachment(question, kind=None):
    # 历史媒体问题也可以选到工具，但只有指向眼前或即将发送的画面才接后补图。
    if re.search("上次|之前|刚才那|前面那|昨天|上周|上个|去年|原来那|最早|历史", question):
        return False
    if not (re.search(r"这[个张幅段]?(?:图|照片|截图|表情|视频|录屏|画面)|看[下看一]*图|"
                      r"图片|截图|表情包|照片|视频|录屏|画面|图里|图上|图中|图好笑", question)
            or _POINTING.fullmatch(question.strip())):
        return False
    if kind == "image" and re.search("视频|录屏|录像", question):
        return False
    if kind == "video" and re.search("图片|截图|照片|张图", question):
        return False
    return kind in (None, "image", "video")


def quoted(cited):
    try:
        ref=json.loads(cited.removesuffix("）"))
        kind=media.REFERENCE_TYPES.get(ref["原文"].strip().lower())
        if kind and isinstance(ref["作者"],str) and ref["作者"].strip():
            return kind,ref["作者"].strip()
    except (AttributeError,ValueError,KeyError,TypeError):
        pass


def catalog(home,local,now,event,*,archive_db=None,group=None,attachment=None):
    """按提问实际入站位置截断。主号独有消息没有入站序号，同秒的不作候选。"""
    jobs=[]
    before=now
    with inbox._open(home) as (db,state):
        if state:
            scope=inbox._scope(local)
            source=db.execute("SELECT rowid,stamp FROM bot_inbox WHERE scope=? AND event_id=?",(scope,event)).fetchone()
            before=min(now,source[1]) if source else now
            if attachment:
                # 由入站线程按原问和同一发言人配对。移交归档后 sender 会清空，
                # 这时仍只接受这两个已绑定的精确事件，绝不扩大时间窗。
                if not source or not media.exists(db):
                    return []
                sender, key, kind = attachment
                if not sender.startswith("display:") or not sender[8:]:
                    return []
                row = db.execute("""SELECT j.event_id,j.kind,j.status,i.stamp,i.sender
                    FROM desktop_media j JOIN bot_inbox i USING(scope,event_id)
                    JOIN bot_inbox q ON q.scope=i.scope AND q.rowid=?
                    WHERE j.scope=? AND j.local_gid=? AND j.event_id=? AND j.kind=?
                      AND q.sender IN ('',?) AND i.sender IN ('',?) AND i.rowid>q.rowid
                      AND i.stamp BETWEEN q.stamp AND min(?,q.stamp+12)""",
                    (source[0], scope, local, key, kind, sender, sender, now)).fetchone()
                return [dict(row, age=0)] if row else []
            if media.exists(db):
                rows=db.execute("""SELECT j.event_id,j.kind,j.status,i.stamp,i.sender FROM desktop_media j
                    JOIN bot_inbox i USING(scope,event_id)
                    WHERE j.scope=? AND j.local_gid=? AND i.stamp<=? AND i.rowid<?
                    ORDER BY i.rowid DESC LIMIT 128""",(scope,local,before,source[0] if source else 2**63-1))
                jobs=[dict(r,age=before-r["stamp"]) for r in rows]
    if attachment or archive_db is None or group==local:
        return jobs
    rows=archive_db.execute("""SELECT m.id,m.group_id,m.message_id,m.type,m.timestamp,e.event_id
        FROM messages m JOIN groups g USING(account_id,group_id)
        JOIN desktop_groups d ON d.main_gid=m.group_id AND d.local_gid=?
        LEFT JOIN desktop_events e ON e.message_row=m.id
        WHERE m.account_id='main' AND m.group_id=? AND g.kind='group' AND m.type IN (1,3)
          AND m.timestamp<? AND left(m.message_id,8)<>'desktop:'
        ORDER BY m.timestamp DESC,m.position DESC,m.id DESC LIMIT 128""",(local,group,int(before))).fetchall()
    states=mac_media.statuses(home,[r[:4] for r in rows])
    desktop={j["event_id"]:j for j in jobs}
    for mid,_,_,_,stamp,ev in rows:
        if mid not in states:
            continue
        kind,status,*_=states[mid]
        if ev:
            # 已关联的副号事件仍须经过入站序号检查，不得从主号绕过。
            if ev in desktop and desktop[ev]["kind"]==kind and desktop[ev]["status"]!="published":
                desktop[ev]["status"]=status
        else:
            jobs.append(dict(event_id=f"main:{mid}",main_id=mid,kind=kind,status=status,
                             stamp=stamp,age=before-stamp,before=int(before)))
    return sorted(jobs,key=lambda j:j["stamp"],reverse=True)[:128]


def _checked(kind,content):
    from .reasoning import unsafe
    if (not content or not content.startswith("["+media.LABELS[kind]+"·机器识别] ") or unsafe(content)
            or safety.violation(content,request=True) or safety.untrusted(content)):
        return ""
    return content


def _reference(home,local,event,ref):
    if not event:
        return
    kind,author=ref
    with inbox._open(home) as (db,state):
        if not state or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_media_refs'").fetchone():
            return
        scope=inbox._scope(local)
        row=db.execute("""SELECT j.status,j.summary,j.sha FROM desktop_media_refs j
                JOIN bot_inbox i USING(scope,event_id)
                WHERE j.scope=? AND j.local_gid=? AND j.event_id=? AND j.kind=? AND j.author_hash=?""",
                (scope,local,event,kind,media.author_hash(author))).fetchone()
        if not row:
            return
        if row["status"]=="linked":
            source=media.originals(db,scope,event,kind,row["sha"])
            return "linked",(source[0] if source else None,_checked(kind,row["summary"]))
        return row["status"],_checked(kind,row["summary"])


def _direct(home,archive,secondary,group,local,event,ref,now,end,trace):
    kind,author=ref
    result=_reference(home,local,event,ref)
    while result and result[0]=="pending" and time.monotonic()<end:
        time.sleep(.3)
        result=_reference(home,local,event,ref)
    if not result:
        return
    state,value=result
    if state not in ("linked","ready") or not value:
        trace("media_reference",kind=kind,status=state)
        return
    ids=[]
    # 等待期间群绑定可能改变。再次确认后才允许把原件交给本轮。
    with archive() as db:
        if (secondary(db) or group)!=local:
            raise PermissionError
        if state=="linked":
            source,focused=value
            job=dict(event_id=source,kind=kind,status="published")
            rows=records(db,group,local,[job],now) if source else []
            value=focused or (rows[0]["text"] if len(rows)==1 else "")
            if not value:
                return
            ids=[row["id"] for row in rows]
    trace("media",ids=ids,quoted=True,history=False,ready=1,source="digest" if ids else "viewer")
    return dict(状态="已直接核对微信引用原件",材料=[
        dict(引用署名=author,类型=media.LABELS[kind],观察=value,状态="可用")])


def records(db,group,local,jobs,now,*,query=None,window=None):
    from .reasoning import unsafe
    if not jobs:
        return []
    since,until=window or (0,int(now)+1)
    stop=min(until,int(now)+1)
    ids=[r["event_id"] for r in jobs]
    fields="""SELECT m.id,m.timestamp,m.sender_name,m.type,m.content,e.event_id
        FROM desktop_events e JOIN messages m ON m.id=e.message_row
        JOIN desktop_groups d ON d.local_gid=e.local_gid AND m.group_id=coalesce(d.main_gid,d.local_gid)
        JOIN groups g ON g.account_id=m.account_id AND g.group_id=m.group_id
        WHERE e.local_gid=? AND m.account_id='main' AND g.kind='group'
          AND m.group_id IN (?,?) AND m.type IN (1,3) AND m.timestamp>=? AND m.timestamp<? """
    known={r["event_id"]:r for r in jobs}
    hits=[]
    if query:
        with autonomous.budget(6):
            hits=search.search_room(db,query,group_id=group,secondary=local,embed=models.embed,
                model=models.EMBED_MODEL,limit=16,since=since,until=stop)
    matched=[r["id"] for r in hits]
    if matched:
        fields+=" AND (e.event_id IN ("+",".join("?" for _ in ids)+") OR m.id IN ("+",".join("?" for _ in matched)+"))"
    else:
        fields+=" AND e.event_id IN ("+",".join("?" for _ in ids)+")"
    rows=db.execute(fields+" ORDER BY m.timestamp DESC,m.position DESC,m.id DESC",
                    (local,group,local,since,stop,*ids,*matched)).fetchall()
    main=[j["main_id"] for j in jobs if "main_id" in j]
    if main or (matched and group!=local):
        cutoff=min([stop]+[j["before"] for j in jobs if "main_id" in j])
        rows.extend(db.execute("""SELECT m.id,m.timestamp,m.sender_name,m.type,m.content,
                'main:'||m.id::text AS event_id
            FROM messages m JOIN groups g USING(account_id,group_id)
            JOIN desktop_groups d ON d.main_gid=m.group_id AND d.local_gid=?
            WHERE m.account_id='main' AND m.group_id=? AND g.kind='group' AND m.type IN (1,3)
              AND m.timestamp>=? AND m.timestamp<? AND m.id=ANY(?::bigint[])
              AND left(m.message_id,8)<>'desktop:'
              AND NOT EXISTS (SELECT 1 FROM desktop_events e WHERE e.message_row=m.id)
            ORDER BY m.timestamp DESC,m.position DESC,m.id DESC""",
            (local,group,since,cutoff,main+matched)).fetchall())
        rows.sort(key=lambda r:r["timestamp"],reverse=True)
    result=[]
    for row in rows:
        kind="image" if row["type"]==1 else "video"
        name=row["sender_name"]
        if unsafe(name) or safety.violation(name) or safety.untrusted(name):
            continue
        job=known.get(row["event_id"])
        if job and job["kind"]!=kind:
            continue
        content=_checked(kind,row["content"])
        if not content and not job:
            continue
        result.append(dict(id=row["id"],event=row["event_id"],name=name,stamp=row["timestamp"],
                           kind=kind,text=content,status=job["status"] if job else "published"))
    if matched:
        result.sort(key=lambda r:matched.index(r["id"]) if r["id"] in matched else len(matched))
    return result


def choose(rows,kind,author,directory):
    candidates=[r for r in rows if not kind or r["kind"]==kind]
    if author:
        target=directory.lookup(author)
        if target.ambiguous:
            return []
        candidates=[r for r in candidates if r["name"]!="发送人未知" and
                    (r["name"]==author or target.person and directory.lookup(r["name"]).person==target.person)]
    return candidates


def retrieve(home,archive,secondary,group,event,core,cited,history,root,directory,now,window,consult,trace,
             *, attachment=None):
    """引用优先。普通候选限提问前，后补图只按监听器确认的事件读取。"""
    from . import postgres
    if directory.group!=group:
        raise PermissionError
    with archive() as db:
        if not isinstance(db,postgres.Archive):
            return
        local=secondary(db) or group
    ref=quoted(cited)
    if attachment and (cited or window or directory.sender(attachment[0]).ambiguous
                       or not accepts_attachment(core, attachment[2])):
        return
    end=time.monotonic()+min(25,max(0,autonomous.timeout()-17))
    if ref:
        direct=_direct(home,archive,secondary,group,local,event,ref,now,end,trace)
        if direct:
            return direct
    def scoped_catalog():
        with archive() as db:
            if not isinstance(db,postgres.Archive) or (secondary(db) or group)!=local:
                raise PermissionError
            return catalog(home,local,now,event,archive_db=db,group=group,attachment=attachment)
    jobs=scoped_catalog()
    if not jobs:
        if ref:
            return dict(状态="本次未取得引用原件或同群候选",材料=[])
        return
    recent=[r for r in jobs if now-r["stamp"]<=900]
    kind,author=ref or (None,None)
    history_mode=bool(window)
    if attachment:
        kind, author = attachment[2], attachment[0][8:]
        trace("media_attachment", kind=kind, matched=True)
    elif not ref:
        if re.search("视频|录屏|录像", core) and not re.search("图片|照片|截图|表情|张图", core):
            kind = "video"
        elif re.search("图片|照片|截图|表情|张图", core) and not re.search("视频|录屏|录像", core):
            kind = "image"
        history_mode = bool(window) or bool(re.search("上次|之前|昨天|上周|上个|去年|历史|以前", core))
    jobs=[r for r in jobs if not kind or r["kind"]==kind]
    if not history_mode:
        jobs=[r for r in jobs if (r["age"]<=3600 if ref else now-r["stamp"]<=900)]
    if not jobs and not ref and not history_mode:
        return
    def fetch(query=None):
        with archive() as db:
            if not isinstance(db,postgres.Archive) or (secondary(db) or group)!=local:
                raise PermissionError
            return records(db,group,local,jobs,now,query=query,window=window if history_mode else None)
    end=min(end,time.monotonic()+min(19,max(0,autonomous.timeout()-10)))
    rows=fetch(core if history_mode else None)
    # 先等待归档移交完成，防止把更早的一条错作最新；轮询中重查 catalog 状态，失败/不可用时立刻停止空转。
    while len(rows)<len(jobs) and not history_mode and time.monotonic()<end:
        fresh_status={j["event_id"]:j["status"] for j in scoped_catalog()}
        seen_events={x["event"] for x in rows}
        if not any(fresh_status.get(r["event_id"], r["status"]) in ("pending","ready")
                   and r["event_id"] not in seen_events for r in jobs):
            break
        time.sleep(.35)
        rows=fetch()
    candidates=choose(rows,kind,author,directory)
    if not candidates:
        return dict(状态="未匹配可用媒体",材料=[])
    # 直接将最多 3 条候选交给主模型结合上下文自然判断，省去额外 LLM 选图调用
    candidates=candidates[:3]
    if any(not r["text"] and r["status"] in ("pending","ready") for r in candidates):
        selected={r["event"] for r in candidates}
        jobs=[r for r in jobs if r["event_id"] in selected]
        while time.monotonic()<end:
            time.sleep(.45)
            fresh={r["event"]:r for r in fetch()}
            candidates=[fresh.get(r["event"],r) for r in candidates]
            if all(r["text"] for r in candidates):
                break
            statuses={j["event_id"]:j["status"] for j in scoped_catalog()}
            if not any(statuses.get(i) in ("pending","ready") for i in selected):
                break
    trace("media",ids=[r["id"] for r in candidates],quoted=bool(ref),history=history_mode,
          ready=sum(bool(r["text"]) for r in candidates),source="candidates" if ref else "history")
    from .reasoning import _fmt
    return dict(待核对=bool(ref),状态="未能核对引用原件，仅有本群同署名同类型候选" if ref else "本群媒体识别结果",
                材料=[dict(作者=r["name"],时间=_fmt(r["stamp"]),类型=media.LABELS[r["kind"]],
                    观察=r["text"] or None,状态="可用" if r["text"] else "未取得可用结果") for r in candidates])
