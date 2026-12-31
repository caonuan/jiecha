"""主号媒体识别。和副号共享单个媒体进程，模型调用期间不持有归档写锁。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from . import chunks, conversations, inbox, indexer, mac_match, media, media_decode, media_store, postgres as pg, qdrant, safety, sqlite_util


def safe(kind, text):
    prefix = "[" + media.LABELS[kind] + "·机器识别] "
    return (isinstance(text, str) and text.startswith(prefix) and bool(text[len(prefix):].strip())
            and not safety.untrusted(text) and not safety.violation(text, request=True))


def target(db, job):
    return db.execute("""SELECT m.id,m.content,e.local_gid,e.event_id
        FROM messages m JOIN groups g USING(account_id,group_id)
        LEFT JOIN desktop_events e ON e.message_row=m.id AND NOT e.provisional
        WHERE m.account_id='main' AND g.kind='group' AND m.group_id=? AND m.message_id=?
        AND m.type=? AND left(m.message_id,8)<>'desktop:'""",
        (job["gid"], job["mid"], media.TYPES[job["kind"]])).fetchone()


def current(side, job):
    return side.execute("""SELECT 1 FROM assets WHERE gid=? AND mid=? AND kind=? AND sha=? AND variant=?""",
                        tuple(job[k] for k in ("gid","mid","kind","sha","variant"))).fetchone()


def refresh_chunks(db, gid, changed):
    """重切包含此消息的片段及其跨段长消息，保留其余片段和向量。"""
    key = ("main", gid)
    ids, old = set(changed), {}
    while True:
        parts = db.execute("""SELECT id,fingerprint,message_ids FROM chunks
            WHERE account_id=? AND group_id=? AND string_to_array(trim(both '[]' from message_ids),',')::bigint[]
                && ?::bigint[]""", (*key, list(ids))).fetchall()
        before = len(ids)
        for cid, fingerprint, packed in parts:
            ids.update(json.loads(packed))
            old[fingerprint] = cid
        if len(ids) == before:
            break
    rows = db.execute("""SELECT id,sender_name,timestamp,content FROM messages
        WHERE account_id=? AND group_id=? AND id=ANY(?::bigint[]) AND content<>''
          AND left(message_id,8)<>'desktop:' ORDER BY timestamp,position,id""", (*key,list(ids)))
    chunks._store(db,key,rows,old)
    if db.execute("""SELECT 1 FROM messages
        WHERE account_id=? AND group_id=? AND id=ANY(?::bigint[]) AND left(message_id,8)='desktop:' LIMIT 1""",
        (*key,list(ids))).fetchone():
        desktop = [r for r in conversations.desktop_rows(db,gid) if r[0] in ids]
        chunks._store(db,key,desktop,old,gap=conversations.GAP)
    if old:
        retired = list(old.values())
        db.execute("DELETE FROM chunks WHERE account_id=? AND group_id=? AND id=ANY(?::bigint[])", (*key,retired))
        db.execute("INSERT INTO conversation_retired SELECT unnest(?::bigint[]) ON CONFLICT DO NOTHING", (retired,))
        qdrant.sync_points(db)


def desktop_job(queue, row, kind):
    if not row or not row[2]:
        return None
    return queue.execute("""SELECT sha,bytes,status,summary FROM desktop_media
        WHERE scope=? AND local_gid=? AND event_id=? AND kind=?""",
        (inbox._scope(row[2]),row[2],row[3],kind)).fetchone()


def source(home, side, job):
    if not current(side,job):
        raise PermissionError
    sha, size = job["sha"], job["size"]
    if job["kind"] == "image":
        thumb = side.execute("""SELECT sha,size FROM previews JOIN preview_v2 USING(original)
                             WHERE original=?""", (sha,)).fetchone()
        if not thumb:
            raise FileNotFoundError
        if thumb[0] != sha:
            with media_store.verified(home, sha, size):
                pass
        sha, size = thumb
    return sha, size


def reusable(home, side, job, file_sha, length, row, desktop):
    kind = job["kind"]
    if desktop and desktop[2] in ('ready','published'):
        same = desktop[0] in (job["sha"], file_sha) or mac_match.same(
            home,kind,tuple(desktop[:2]),(file_sha,length),for_reuse=True)
        text = desktop[3] if desktop[2] == "ready" else row[1]
        if (same or job["variant"] == "thumb") and safe(kind,text):
            return text, "desktop"
    previous = side.execute("""SELECT summary FROM mac_jobs WHERE gid=? AND kind=? AND sha=?
        AND status='published' AND origin IN ('model','cache') AND mid<>? LIMIT 1""",
        (job["gid"],kind,job["sha"],job["mid"])).fetchone()
    if previous and safe(kind,previous[0]):
        return previous[0], "cache"
    return None


def next_job(side, pair=None):
    args = () if not pair else pair
    extra = "" if not pair else " AND j.gid=? AND j.mid=?"
    cur = side.execute("""SELECT j.*,a.size FROM mac_jobs j JOIN assets a USING(gid,mid,kind,sha,variant)
        WHERE j.status IN ('ready','pending') AND j.due<=?""" + extra + """
        ORDER BY j.status='ready' DESC, a.variant='full' DESC, a.stamp DESC, j.rowid LIMIT 1""",
        (time.time(),*args))
    row = cur.fetchone()
    return dict(zip([field[0] for field in cur.description], row)) if row else None


def mark(side, job, status, *, summary=None, origin=None, detail=None, delay=0, attempt=0):
    with side:
        side.execute("""UPDATE mac_jobs SET status=?,summary=?,origin=?,detail=?,due=?,attempts=attempts+?
                    WHERE gid=? AND mid=? AND kind=? AND sha=? AND variant=?""",
                    (status,summary,origin,detail,time.time()+delay,attempt,
                     job["gid"],job["mid"],job["kind"],job["sha"],job["variant"]))


def publish(home, side, job):
    text = job["summary"]
    if not safe(job["kind"], text):
        raise ValueError
    with indexer.writer_lock(home, wait=True, timeout=8), closing(pg.Archive()) as db, db:
        row = target(db, job)
        if not row or not current(side, job):
            raise PermissionError
        old = row[1]
        placeholder = old in ("", "[图片]", "[视频]")
        if old != text and (placeholder or (job["variant"] == "full" and safe(job["kind"], old))):
            db.execute("UPDATE messages SET content=? WHERE id=?", (text, row[0]))
            refresh_chunks(db, job["gid"], {row[0]})
        elif old != text:
            # 不覆盖人工正文或更高质量的既有结果。
            mark(side, job, "preserved", origin="existing")
            return
    mark(side, job, "published", summary=text, origin=job["origin"], detail=job["detail"])


def trim_jpeg_copy(path):
    """少数微信缩略图在 JPEG 结束标记后带短尾，ffprobe 无法探测。只处理临时副本。"""
    with path.open("r+b") as f:
        if f.read(3) != b"\xff\xd8\xff":
            return
        size = f.seek(0, 2)
        f.seek(max(3, size-66))
        tail = f.read()
        end = tail.rfind(b"\xff\xd9")
        if end >= 0 and end+2 < len(tail):
            f.truncate(size-len(tail)+end+2)


def process(home, side, queue, speech, job):
    kind = job["kind"]
    try:
        if job["status"] != "ready":
            with closing(pg.Archive(readonly=True)) as db:
                row = target(db, job)
                binding = db.execute("SELECT local_gid FROM desktop_groups WHERE main_gid=?", (job["gid"],)).fetchone()
            if row and not row[2] and binding and job["variant"]=="full":
                if mac_match.reconcile(home,side,queue,binding[0],job["gid"],refresh_chunks):
                    with closing(pg.Archive(readonly=True)) as db:
                        row = target(db,job)
            if not row:
                raise PermissionError
            desktop = desktop_job(queue,row,kind)
            sha, size = source(home,side,job)
            reused = reusable(home,side,job,sha,size,row,desktop)
            if reused:
                text, origin = reused
                detail = "same_file" if origin == "cache" else "desktop"
            elif job["variant"] == "thumb" and desktop and desktop[2] in ("pending","ready"):
                mark(side, job, "pending", delay=15)
                return
            else:
                with tempfile.TemporaryDirectory(prefix="wx-main-") as tmp:
                    path = Path(tmp)/"sample"
                    with media_store.verified(home,sha,size) as src,path.open("xb") as out:
                        shutil.copyfileobj(src,out)
                    if kind == "image":
                        trim_jpeg_copy(path)
                    result = media_decode.analyze(path,kind,speech)
                text = media.description(result)
                detail = json.dumps({k:result[k] for k in ("duration","frames","audio")})
                origin = "model"
            mark(side,job,"ready",summary=text,origin=origin,detail=detail,attempt=int(origin=="model"))
            job.update(status="ready",summary=text,origin=origin,detail=detail)
        publish(home,side,job)
        print("主号媒体", kind, job["origin"], flush=True)
    except Exception as exc:
        detail = type(exc).__name__
        if job["status"] == "ready" and not isinstance(exc,(PermissionError, ValueError)):
            mark(side,job,"ready",summary=job["summary"],origin=job["origin"],detail=job["detail"],delay=15)
        elif isinstance(exc, sqlite3.OperationalError) or detail in ("OperationalError", "LockNotAvailable"):
            # 存储短暂不可用时不消耗模型重试次数。
            mark(side,job,"pending",detail=detail,delay=30)
        else:
            failed = job["attempts"] >= 2 or isinstance(exc,(ValueError,PermissionError))
            mark(side,job,"failed" if failed else "pending",attempt=1,detail=detail,delay=15)
        print("主号媒体待核",kind,detail,flush=True)


def open_side(home):
    path = home / "mac-media.sqlite3"
    if path.is_symlink() or not path.is_file():
        return None
    side = sqlite_util.open_db(path, timeout=8, busy_ms=8000, schema_tag="mac_side")
    if side.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mac_jobs'").fetchone():
        return side
    side.close()
    return None


def work(home, queue, speech):
    side = open_side(home)
    if side is None:
        return False
    with closing(side):
        job = next_job(side)
        if not job:
            return False
        process(home,side,queue,speech,job)
        return True


def replaces_thumb(home, gid, mid, kind, old):
    """副号完整文件晚到时，只升级本消息先前发布的主号缩略图说明。"""
    if not safe(kind, old):
        return False
    side = open_side(home)
    if side is None:
        return False
    with closing(side):
        return bool(side.execute("""SELECT 1 FROM mac_jobs JOIN assets USING(gid,mid,kind,sha,variant)
            WHERE gid=? AND mid=? AND kind=? AND variant='thumb' AND status='published'
              AND origin IN ('model','cache') AND summary=?""", (gid,mid,kind,old)).fetchone())


def prefer_main(home, queue, speech, desktop):
    """副号交接件仍先校验入原件库。确认同一行主号完成后才跳过副号推理。"""
    try:
        return _prefer_main(home, queue, speech, desktop)
    except Exception as exc:
        # 对账或主库短时不可用时，副号仍能独立识别并暂存待发布结果。
        print("主号对账暂不可用", type(exc).__name__, flush=True)
        return False


def _prefer_main(home, queue, speech, desktop):
    side = open_side(home)
    if side is None:
        return False
    with closing(side):
        with closing(pg.Archive(readonly=True)) as db:
            bound = db.execute("SELECT main_gid FROM desktop_groups WHERE local_gid=?", (desktop["local_gid"],)).fetchone()
        if bound and bound[0]:
            mac_match.reconcile(home,side,queue,desktop["local_gid"],bound[0],refresh_chunks)
        with closing(pg.Archive(readonly=True)) as db:
            row = db.execute("""SELECT m.group_id,m.message_id,m.content FROM desktop_events e
                JOIN desktop_groups d USING(local_gid) JOIN messages m ON m.id=e.message_row
                WHERE e.local_gid=? AND e.event_id=? AND NOT e.provisional AND m.group_id=d.main_gid
                  AND m.account_id='main' AND m.type=?""", (desktop["local_gid"],desktop["event_id"],
                media.TYPES[desktop["kind"]])).fetchone()
        if not row:
            return False
        job = next_job(side,row[:2])
        if job and job["variant"]=="full":
            process(home,side,queue,speech,job)
        done = side.execute("""SELECT j.summary FROM mac_jobs j JOIN assets a USING(gid,mid,sha,variant,kind)
            WHERE gid=? AND mid=? AND kind=? AND variant='full' AND status='published'""",
            (*row[:2],desktop["kind"])).fetchone()
        return bool(done and safe(desktop["kind"],done[0]) and (job or row[2] == done[0]))
