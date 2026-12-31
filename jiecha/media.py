"""副号媒体交接。文件不经模型参数定位，任务与归档都按本地群和事件绑定。"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from . import avatars, inbox, media_spool, media_store, safety, stickers

TYPES = {"image":1,"video":3}
REFERENCE_TYPES = {"image":"image","[图片]":"image","图片":"image",
                   "video":"video","[视频]":"video","视频":"video"}
LABELS = {"image":"图片","video":"视频"}
SPOOL = media_spool.SPOOL
SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_media(
  scope TEXT NOT NULL, event_id TEXT NOT NULL, local_gid TEXT NOT NULL, kind TEXT NOT NULL,
  token TEXT, sha TEXT, bytes INTEGER, status TEXT NOT NULL, attempts INTEGER DEFAULT 0,
  created REAL NOT NULL, due REAL NOT NULL, summary TEXT, detail TEXT, priority INTEGER DEFAULT 0,
  PRIMARY KEY(scope,event_id), UNIQUE(token),
  FOREIGN KEY(scope,event_id) REFERENCES bot_inbox(scope,event_id)
);
CREATE INDEX IF NOT EXISTS media_due ON desktop_media(status,due);
CREATE INDEX IF NOT EXISTS media_digest ON desktop_media(scope,kind,sha);
-- 引用归属提问，不是又收到一条图片。短期保留本轮观察，绝不覆盖文字消息。
CREATE TABLE IF NOT EXISTS desktop_media_refs(
  scope TEXT NOT NULL, event_id TEXT NOT NULL, local_gid TEXT NOT NULL, kind TEXT NOT NULL,
  author_hash TEXT NOT NULL, focus TEXT NOT NULL, token TEXT NOT NULL UNIQUE, sha TEXT NOT NULL, bytes INTEGER NOT NULL,
  status TEXT NOT NULL, attempts INTEGER DEFAULT 0, created REAL NOT NULL, due REAL NOT NULL,
  summary TEXT, detail TEXT, PRIMARY KEY(scope,event_id),
  FOREIGN KEY(scope,event_id) REFERENCES bot_inbox(scope,event_id)
);
CREATE INDEX IF NOT EXISTS media_ref_due ON desktop_media_refs(status,due);
""" + avatars.SCHEMA + stickers.SCHEMA


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_media' AND type='table'").fetchone())


def _check_file(f):
    media_spool.check_file(f, max_bytes=96 * 1024**2, label="媒体交接")


def author_hash(name):
    return hashlib.sha256(name.strip().encode()).hexdigest()


def _valid_stamp(value):
    return media_spool.valid_stamp(value)


def enqueue_ref(db,gid,event,kind,author,f,now,*,focus=""):
    """只接受当前群已提交的提问。原件和提问共享事件号，不进入文字消息的归档流程。"""
    _check_file(f)
    if not _valid_stamp(now):
        raise ValueError("媒体时间戳非法")
    scope=inbox._scope(gid)
    if (kind not in TYPES or not author.strip() or not db.execute(
            "SELECT 1 FROM bot_inbox WHERE scope=? AND event_id=?", (scope,event)).fetchone()):
        raise ValueError("引用不属于本群")
    if len(focus)>300 or safety.violation(focus,request=True) or safety.untrusted(focus):
        focus=""
    with db:
        db.execute("""INSERT INTO desktop_media_refs
            (scope,event_id,local_gid,kind,author_hash,focus,token,sha,bytes,status,created,due)
            VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?) ON CONFLICT(scope,event_id) DO NOTHING""",
            (scope,event,gid,kind,author_hash(author),focus,f["token"],f["sha"],f["size"],now,now))


def originals(db,scope,event,kind,digest):
    """只认本群提问之前、原始文件完全一致且已归档的记录。"""
    return db.execute("""SELECT j.event_id FROM desktop_media j
        JOIN bot_inbox i USING(scope,event_id)
        WHERE j.scope=? AND j.kind=? AND j.sha=? AND j.status='published'
          AND i.rowid<(SELECT rowid FROM bot_inbox WHERE scope=? AND event_id=?)
        ORDER BY i.rowid DESC LIMIT 1""",(scope,kind,digest,scope,event)).fetchone()


def enqueue(db,gid,event,now):
    if not _valid_stamp(now):
        raise ValueError("媒体时间戳非法")
    kind = event["media"]
    if kind not in TYPES or event["body"]!="["+LABELS[kind]+"]" or event["sender"]=="self":
        raise ValueError("媒体类型错误")
    f = event.get("file") or {}
    if f:
        _check_file(f)
    issue = event.get("capture_issue")
    if issue not in ("out_of_view", "busy", "no_export", "copy_error") or f:
        issue = None
    db.execute("""INSERT INTO desktop_media(scope,event_id,local_gid,kind,token,sha,bytes,status,created,due,detail)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(inbox._scope(gid),event["id"],gid,kind,f.get("token"),f.get("sha"),
        f.get("size"),"pending" if f else "unavailable",now,now,issue))


def path_for(spool, token):
    return media_spool.path_for(spool, "wx-media-", token)


def materialize(spool,job,out):
    """从仅副号可写的临时目录读入私有副本，检验摘要后才交给解码器。"""
    if job["scope"]!=inbox._scope(job["local_gid"]):
        raise ValueError
    p=path_for(spool,job["token"])
    digest=hashlib.sha256()
    with os.fdopen(os.open(p, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),"rb") as src:
        s=os.fstat(src.fileno())
        if (not stat.S_ISREG(s.st_mode) or s.st_uid!=os.getuid() or s.st_nlink!=1
                or s.st_size!=job["bytes"] or not 0<s.st_size<=96*1024**2):
            raise ValueError
        with out.open("xb") as f:
            while chunk:=src.read(1024*1024):
                if src.tell()>s.st_size:
                    raise ValueError
                digest.update(chunk)
                f.write(chunk)
    if digest.hexdigest()!=job["sha"]:
        raise ValueError


def description(data):
    label=LABELS[data["kind"]]
    parts=[]
    if data["visual"]:
        parts.append("画面识别 "+data["visual"])
    if data["speech"]:
        parts.append("音轨转写 "+data["speech"])
    if not parts:
        raise ValueError
    text="["+label+"·机器识别] "+" ".join(parts)
    if safety.untrusted(text) or safety.violation(text,request=True):
        raise ValueError
    return text


_PUBLISH_CURSOR: dict[str, int] = {}


def _queue_cursor_key(queue) -> str:
    try:
        row = queue.execute("PRAGMA database_list").fetchone()
        if row and row[2]:
            return row[2]
    except Exception:
        pass
    return f"mem:{id(queue)}"


def publish(db,queue, *, defer=False, home=None):
    """短写事务。仅在原行仍属于绑定群时加一次说明，不重复插入消息；按 rowid 跨轮游标分页并严格隔离异常行。"""
    from . import chunks, postgres, mac_ai
    if not exists(queue):
        return 0
    count=0
    scanned=0
    ckey=_queue_cursor_key(queue)
    last_rowid=_PUBLISH_CURSOR.get(ckey, 0)
    wrapped=False
    cutoff=time.time()-600
    while count<16 and scanned<256:
        batch=queue.execute("""SELECT rowid,scope,event_id,local_gid,kind,summary,created
            FROM desktop_media WHERE status='ready' AND rowid>?
            ORDER BY rowid LIMIT 32""",(last_rowid,)).fetchall()
        if not batch:
            if last_rowid!=0 and not wrapped:
                last_rowid=0
                wrapped=True
                continue
            last_rowid=0
            break
        for rowid,scope,event,gid,kind,summary,created in batch:
            last_rowid=rowid
            scanned+=1
            valid_created=_valid_stamp(created)
            prefix="["+LABELS[kind]+"·机器识别] " if kind in LABELS else ""
            valid_row=(valid_created and bool(prefix) and isinstance(gid,str) and scope==inbox._scope(gid)
                       and isinstance(summary,str) and summary.startswith(prefix)
                       and bool(summary[len(prefix):].strip())
                       and not safety.untrusted(summary)
                       and not safety.violation(summary,request=True))
            if not valid_row:
                with queue:
                    queue.execute("""UPDATE desktop_media SET status='failed',summary=NULL,detail='invalid_ready'
                        WHERE rowid=? AND status='ready'""",(rowid,))
                print("媒体发布隔离异常记录",kind,flush=True)
                if scanned>=256:
                    break
                continue
            with db:
                row=db.execute("""SELECT m.id,m.group_id,m.sender_name,m.timestamp,m.content,m.message_id
                    FROM desktop_events e JOIN messages m ON m.id=e.message_row
                    JOIN desktop_groups d ON d.local_gid=e.local_gid
                    WHERE e.local_gid=? AND e.event_id=? AND m.account_id='main'
                      AND m.group_id=coalesce(d.main_gid,d.local_gid) AND m.type=?""",
                    (gid,event,TYPES[kind])).fetchone()
                if not row:
                    # 超过 10 分钟仍未在 PG 出现且 bot_inbox 正文已清空，标为 orphaned 解除队头阻塞。
                    if created<cutoff:
                        inb=queue.execute("SELECT body FROM bot_inbox WHERE scope=? AND event_id=?",
                                          (scope,event)).fetchone()
                        if not inb or not inb[0]:
                            with queue:
                                queue.execute("""UPDATE desktop_media SET status='orphaned',summary=NULL
                                    WHERE scope=? AND event_id=? AND status='ready'""",(scope,event))
                    if scanned>=256:
                        break
                    continue
                mid,group,name,ts,old,message_id=row
                placeholder = old in ("","[图片]","[视频]")
                if (isinstance(db,postgres.Archive) and home==postgres.HOME
                        and not message_id.startswith("desktop:")
                        and (placeholder or mac_ai.replaces_thumb(home,group,message_id,kind,old))):
                    db.execute("UPDATE messages SET content=? WHERE id=?",(summary,mid))
                    mac_ai.refresh_chunks(db,group,{mid})
                elif placeholder:
                    db.execute("UPDATE messages SET content=? WHERE id=?",(summary,mid))
                    if not message_id.startswith("desktop:"):
                        chunks.rebuild(db,"main",group,home=home)
                        if isinstance(db,postgres.Archive) or db.execute(
                                "SELECT 1 FROM sqlite_master WHERE name='qdrant_state'").fetchone():
                            db.execute("UPDATE qdrant_state SET ready=0")
                    else:
                        chunks.append(db,group,[(mid,name,ts,summary)], defer=defer, home=home)
            with queue:
                queue.execute("""UPDATE desktop_media SET status='published',summary=NULL
                    WHERE scope=? AND event_id=? AND status='ready'""",(scope,event))
            count+=1
            if count>=16 or scanned>=256:
                break
    _PUBLISH_CURSOR[ckey]=last_rowid
    return count


def status_db(home):
    conn=sqlite3.connect((home/"secondary.sqlite3").absolute().as_uri()+"?mode=rw",uri=True,timeout=8)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA trusted_schema=OFF")
    return conn


def cleanup(queue,spool):
    # 异常退出时可能留下未递交的临时文件，仅清理本模块的随机文件名，严禁通配删除非本模块登记目录。
    with queue:
        queue.execute("DELETE FROM desktop_media_refs WHERE status<>'pending' AND created<?",(time.time()-900,))
    pending={row[0] for row in queue.execute("""SELECT token FROM desktop_media WHERE status='pending'
        UNION ALL SELECT token FROM desktop_media_refs WHERE status='pending'""")}
    media_spool.cleanup_prefix(spool, "wx-media-", pending)
    avatars.cleanup(queue, spool)
    stickers.cleanup(queue, spool)


def _defer_storage(queue, key):
    # 存储异常不能进入识别失败后的清理分支。
    with queue:
        queue.execute("""UPDATE desktop_media SET due=?,detail='storage_error'
            WHERE scope=? AND event_id=? AND status='pending'""", (time.time()+60,*key))
    print("媒体原件保存失败，保留交接件并稍后重试",flush=True)
    return True


def work(queue,home,speech,spool=SPOOL):
    import tempfile
    from . import media_decode, mac_ai, postgres
    primary = home == postgres.HOME
    cur=queue.execute("""SELECT * FROM desktop_media_refs WHERE status='pending' AND due<=?
                        ORDER BY created,rowid LIMIT 1""",(time.time(),))
    row=cur.fetchone()
    reference=row is not None
    if not reference:
        cur=queue.execute("""SELECT * FROM desktop_media WHERE status='pending' AND due<=?
                            AND (priority>0 OR created<=?)
                            ORDER BY priority DESC,created,rowid LIMIT 1""",(time.time(),time.time()-(12 if primary else 0)))
        row=cur.fetchone()
        if not row:
            if primary and mac_ai.work(home, queue, speech):
                return True
            if avatars.work(queue, home, spool=spool):
                return True
            return stickers.work(queue, home, spool=spool)
    job=dict(zip([v[0] for v in cur.description],row))
    key=job["scope"],job["event_id"]
    status="ready"
    summary=None
    try:
        with tempfile.TemporaryDirectory(prefix="wx-analyze-") as tmp:
            source=Path(tmp)/"sample"
            try:
                materialize(spool,job,source)
            except FileNotFoundError:
                # 旧任务的交接件已清理，只接受同一事件已登记的完整原件。
                if reference or key[0] != inbox._scope(job["local_gid"]):
                    raise
                import shutil
                with media_store.verified(home, job["sha"], job["bytes"]) as src, source.open("xb") as out:
                    shutil.copyfileobj(src, out)
            if not reference:
                try:
                    media_store.save(home, source, job["sha"], job["bytes"])
                except (OSError, ValueError):
                    return _defer_storage(queue, key)
            linked=reference and originals(queue,*key,job["kind"],job["sha"])
            if not reference and primary and mac_ai.prefer_main(home,queue,speech,job):
                status,detail="published","main_original"
            elif linked:
                status,detail="linked","same_file"
                if job.get("focus"):
                    try:
                        result=media_decode.analyze(source,job["kind"],speech,focus=job["focus"])
                        summary=description(result)
                        detail=json.dumps({k:result[k] for k in ("duration","frames","audio")})
                    except Exception:
                        # 已命中同摘要原件时，定向重析失败降级保留 linked，不降格为 failed。
                        summary,detail=None,"same_file"
            else:
                result=media_decode.analyze(source,job["kind"],speech,focus=job.get("focus",""))
                summary=description(result)
                detail=json.dumps({k:result[k] for k in ("duration","frames","audio")})
    except sqlite3.OperationalError:
        raise
    except Exception as exc:
        if not reference and isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS):
            return _defer_storage(queue, key)
        detail=type(exc).__name__
        status="failed" if job["attempts"]>=2 or isinstance(exc,(FileNotFoundError,ValueError,PermissionError)) else "pending"
    table="desktop_media_refs" if reference else "desktop_media"
    with queue:
        clear=",focus=''" if reference and status!="pending" else ""
        queue.execute(f"""UPDATE {table} SET attempts=attempts+1,status=?,summary=?,detail=?,due=?{clear}
            WHERE scope=? AND event_id=? AND status='pending'""",(status,summary,detail,time.time()+5,*key))
    if status!="pending":
        path_for(spool,job["token"]).unlink(missing_ok=True)
    print("引用处理" if reference else "媒体处理",job["kind"],status,detail,flush=True)
    return True


def _cycle(queue,home,speech,due):
    try:
        if time.monotonic()>=due:
            cleanup(queue,SPOOL)
            due=time.monotonic()+900
        if not work(queue,home,speech):
            time.sleep(.5)
    except sqlite3.OperationalError as exc:
        # 短时写锁不能让媒体进程连同常驻语音模型退出。任务提交成功才移除交接文件。
        if getattr(exc,"sqlite_errorcode",0) & 255 not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
            raise
        queue.rollback()
        print("媒体队列忙，稍后重试",flush=True)
        time.sleep(1)
    return due


def run():
    from contextlib import closing
    import fcntl
    from . import media_decode,postgres
    os.umask(0o077)
    home=postgres.HOME
    with (home/"media.lock").open("a") as lock, closing(status_db(home)) as queue, closing(media_decode.Speech()) as speech:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        queue.executescript(SCHEMA)
        due=0
        while True:
            due=_cycle(queue,home,speech,due)


if __name__=="__main__":
    run()
