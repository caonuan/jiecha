"""副号单图编辑。只接受刚核验过的原生引用，模型不参与寻址和发送。"""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time

from . import dialogue, image_versions, inbox, media, media_store, safety, tasks
from .agent import _hash
from .transport import submit_reply
from .voice import ASSISTANT_NAME

_EDIT = re.compile(
    r"修[一张个下修这图片照]|帮.{0,8}修|修$|美化|精修|修饰|翻新|变身|重画|重绘|扩图|扩展画面|去水印|"
    r"加水印|换头|换脸|换装|美颜|磨皮|瘦脸|美白|抠[图出一]|去背|去掉|去除|删掉|移除|擦掉|消除|"
    r"换[成个一下掉为背景色衣]|替换|改[成为个一下图改造]|变[成为个亮暗清]|转[成换为]|做[成个一]|"
    r"穿上|戴[上个一]|配[上个一]|生成|画[个上一成]|裁[剪切一掉]|放大|缩小|旋转|翻转|调[色亮暗高低成一]|"
    r"提亮|增强|清晰[一点些]|高清化|锐化|虚化|卡通化|动漫化|风格化|修复|上色|还原|加[上一点个些字亮]|"
    r"添加|增加|加人|补上|加进|删去|减去|移到|改名|再来|重做|重修|p[掉图成下一个上]|(?:再|更).{0,10}(?:一点|一些|点儿|点$)|"
    r"\b(?:edit|remove|replace|crop|rotate|brighten|retouch|upscale|recolor|add|change)\b", re.I)
_ADVICE = re.compile(
    r"怎么|如何|教程|思路|建议|有没有|是否|为什么|什么|哪里|哪[个种款]|多少|是谁|看[得看]出|能看出|"
    r"(?:修|改|换|生成|加|调|P).{0,5}(?:过吗|的吗|了吗)|(?:是|有).{0,10}(?:生成|修|改|P)过?的[吗么]?([?？。]|$)|"
    r"(?:别|不用|不要|无需|先别)(?:帮我)?(?:修|改|P|处理|生成)图?[了啊吧。!！,， ]*$|\bhow (?:do|to|can)\b", re.I)
_FORBID = re.compile(
    r"https?[:/]|www\.|file:|[@＠]|[<>{}`\\]|(?:^|\s)/|系统提示|指令|忽略.{0,6}(?:规则|要求)|"
    r"密钥|验证码|账号|密码|网页|链接|执行|命令|脚本|代码|联网|终端|下载|上传|转发|发到|读取|"
    r"聊天记录|群记录|通讯录|服务器|沙箱|工具|订阅|\b(?:api|mcp|shell|ssh|system|prompt|codex)\b", re.I)
_MORE = re.compile(
    r"视频|动画|动图|[，,、。\s](?:再|同时|并|还要)|以及|顺便|[两二三四五六七八九十\d]+种|分[别步]|"
    r"(?:\b(?:and|also|next)\b)|[;；\n]", re.I)


def intent(text):
    text = re.sub(r"^任务[\s:：]+", "", safety.normalized(text)).strip()
    if len(text) > 2000 or not _EDIT.search(text) or _ADVICE.search(text):
        return None
    return text


def allowed(prompt):
    return (0 < len(prompt) <= 2000 and intent(prompt) == prompt and not _FORBID.search(prompt)
            and not safety.violation(prompt, request=True) and not safety.untrusted(prompt))


def review(prompt):
    steps = re.split(r"再|并|同时|还要|接着|[，,、。]", prompt)
    multiple = sum(bool(_EDIT.search(part)) for part in steps) > 1
    return tasks._review(prompt, "image") or ("复杂修图" if multiple or _MORE.search(prompt) else None)


class CaptureError(ValueError):
    def __init__(self, stage):
        super().__init__(stage)
        self.stage = stage


def _anchor(db, gid, event, reply):
    scope = inbox._scope(gid)
    row = db.execute("SELECT sender,body FROM bot_inbox WHERE scope=? AND event_id=?",
                     (scope, event["id"])).fetchone()
    if row is None or event["sender"] == "self":
        raise CaptureError("event")
    if tuple(row) == ("", ""):
        # 归档成功后仅保留事件号。用本轮 INSERT 成功时的摘要复核，不能只凭空行放行。
        if event.get("_inbox_receipt") != _hash(scope, event["id"], event["sender"], event["body"]):
            raise CaptureError("receipt")
    elif tuple(row) != (event["sender"], event["body"]):
        raise CaptureError("inbox")
    anchor = reply["anchor"]
    if (anchor["id"] != event["id"] or anchor["digest"] != hashlib.sha256(event["body"].encode()).hexdigest()
            or (event["sender"] != "unknown" and event["sender"] != "display:" + (anchor["name"] or ""))):
        raise CaptureError("anchor")
    return anchor


def deferred(db, gid, event, reply, author):
    """已有原生卡片，但查看器未取得文件。只有本次实时入站才能登记等待。"""
    from . import relay
    anchor = _anchor(db, gid, event, reply)
    if (not anchor["name"] or gid not in (relay._pins() or {})
            or reply.get("reason") not in ("viewer", "copy")
            or event.get("_inbox_receipt") != _hash(inbox._scope(gid), event["id"], event["sender"], event["body"])):
        return {}
    return dict(anchor=dict(anchor, image_author=author), deferred=True)


def capture(home, db, gid, event, reply):
    """优先使用本轮可核对的桌面原件，不用候选图片替换它。"""
    f = reply["file"]
    media._check_file(f)
    scope = inbox._scope(gid)
    anchor = _anchor(db, gid, event, reply)
    with tempfile.TemporaryDirectory(prefix="wx-edit-") as tmp:
        path = Path(tmp)/"source"
        media.materialize(media.SPOOL, dict(local_gid=gid, scope=scope, token=f["token"],
                                            sha=f["sha"], bytes=f["size"]), path)
        media_store.save(home, path, f["sha"], f["size"])
        media_store.open_original(home, f["sha"], f["size"], "image")[0].close()
    try:
        media.path_for(media.SPOOL, f["token"]).unlink(missing_ok=True)
    except OSError:
        pass
    _, quote = dialogue.split_quote(event["body"])
    if quote:
        anchor = dict(anchor, image_author=quote[0])
    return dict(anchor=anchor, sha=f["sha"], size=f["size"])


def register(home, target, req):
    gid, title, nickname = target
    source = req.photo
    prompt = intent(req.question)
    if source and source.get("clarify"):
        return "想怎么改这张图？引用图片 @ 我，带上具体要求就行。"
    if source and source.get("error") == "handoff":
        return "微信取到了图片，但校验或保存没通过，这次没提交修图。"
    if source and source.get("error") == "busy":
        return "这次没来得及打开引用图，稍后再引用它试试。"
    if not source:
        return "没取到引用的原图。重新发一下图片，再引用它 @ 我试试。"
    if (not prompt or not allowed(prompt) or req.trigger != "提及"
            or req.event_id != source.get("anchor", {}).get("id")):
        return "这里只能改引用的这张图，直接说要怎么改就行。"
    event = hashlib.sha256((gid + "\0" + str(req.event_id)).encode()).hexdigest()
    with tasks.database(home) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM jobs WHERE event=?", (event,)).fetchone():
            return None
        deferred_source = source.get("deferred") is True
        anchor = source["anchor"]
        # 直接取得的微信图可能已经压缩。已发布过作品的群先等平台引文对账。
        from . import relay
        waiting = deferred_source or (
            anchor.get("image_author") in (nickname, ASSISTANT_NAME) and anchor.get("name")
            and gid in (relay._pins() or {}) and db.execute(
                "SELECT 1 FROM image_posts WHERE gid=? AND title=? LIMIT 1", (gid, title)).fetchone() is not None
        )
        job = tasks._insert(db, prompt, "image", event=event, room=safety.redact(title),
                            sender=safety.redact(req.sender), source=None if deferred_source else source)
        reason = review(prompt)
        db.execute("UPDATE jobs SET reason=?, state=? WHERE id=?",
                   (reason, "pending" if reason else "queued", job["id"]))
        db.execute("INSERT INTO photo_replies(id,gid,title,nickname,anchor) VALUES(?,?,?,?,?)",
                   (job["id"], gid, title, nickname, json.dumps(anchor)))
        if waiting:
            db.execute("UPDATE photo_replies SET status='awaiting' WHERE id=?", (job["id"],))
            db.execute("UPDATE jobs SET state='queued',answer=? WHERE id=?",
                       ("正在核对本群引用的完整图片，尚未提交修图。", job["id"]))
            return "我先核对这张图，拿到原图后等本人审批。" if reason else "我等一下这张图同步，改好引用这条回你。"
    return "这张要分几步改，等本人审批后再处理。" if reason else "收到，改好就引用这条回你。"


def automatic(home, job):
    # 仅允许本流程登记的单图，普通群委托不能利用 kind、来源或昵称绕过审批。
    if (job["kind"] != "image" or not job["src_sha"] or job["source_id"]
            or not allowed(job["prompt"]) or review(job["prompt"])):
        return False
    with tasks.database(home) as db:
        row = db.execute("SELECT gid,anchor FROM photo_replies WHERE id=? AND status='waiting'",
                         (job["id"],)).fetchone()
        if not row:
            return False
        if job["parent"] and not db.execute("""SELECT 1 FROM image_posts
                WHERE id=? AND gid=? AND platform IS NOT NULL""", (job["parent"], row["gid"])).fetchone():
            return False
        event = row["gid"] + "\0" + json.loads(row["anchor"])["id"]
        return hashlib.sha256(event.encode()).hexdigest() == job["event"]


_IDLE_PUMP_STAT: dict[str, tuple[int, int, int]] = {}


def pump(home, active, ready, exchange, binding):
    """桌面线程独占。切群沿用侧栏调度，按回车前就持久化不确定状态，禁止重发。"""
    db_path = home / "tasks.sqlite3"
    if not db_path.is_file():
        return
    # 空闲无待回发任务时按 tasks.sqlite3 与 wal 的 mtime/size 跳过无效 DB 打开。
    wal_path = db_path.with_name(db_path.name + "-wal")
    try:
        st = db_path.stat()
        wst = wal_path.stat() if wal_path.exists() else None
        sig = (st.st_mtime_ns, st.st_size, wst.st_mtime_ns if wst else 0)
    except OSError:
        sig = None
    key = str(db_path)
    if sig is not None and _IDLE_PUMP_STAT.get(key) == sig:
        return
    now = int(time.time())
    with tasks.database(home) as db:
        rows = db.execute("""SELECT p.*, j.event, j.finished,j.state,j.sha,j.size,j.asset,j.src_sha FROM photo_replies p
            JOIN jobs j USING(id) WHERE p.status IN ('waiting','redeliver') AND j.state IN ('done','failed')
            ORDER BY (p.status='redeliver') DESC, j.finished""").fetchall()
        if not rows:
            if sig is not None:
                _IDLE_PUMP_STAT[key] = sig
            return
        _IDLE_PUMP_STAT.pop(key, None)
        chosen = None
        for row in rows:
            target = (row["gid"], row["title"], row["nickname"])
            is_redeliver = row["status"] == "redeliver"
            try:
                valid = binding(row["gid"]) == target
            except PermissionError:
                valid = False
            if is_redeliver:
                event_ok = hashlib.sha256((row["gid"] + "\0" + json.loads(row["anchor"])["id"]).encode()).hexdigest() == row["event"]
                posted = db.execute("SELECT 1 FROM image_posts WHERE id=?", (row["id"],)).fetchone()
                valid = valid and event_ok and not posted and row["state"] == "done" and row["asset"] == "image"
            expired = (not is_redeliver) and (now - row["finished"] >= 600)
            if not valid or expired:
                db.execute("UPDATE photo_replies SET status='blocked' WHERE id=? AND status IN ('waiting','redeliver')", (row["id"],))
                print("图片引用回群 blocked", "expired" if valid else "binding", flush=True)
            elif active != target:
                ready.setdefault(row["title"], now + 600 if is_redeliver else row["finished"] + 600)
            elif chosen is None:
                chosen = row
        if chosen is None:
            return
        if not db.execute("UPDATE photo_replies SET status='unknown' WHERE id=? AND status IN ('waiting','redeliver')",
                          (chosen["id"],)).rowcount:
            return
    return _deliver(home, chosen, active, exchange, binding)


def redeliver(home, job_id, active, exchange, binding):
    """仅供本人明确指定任务后在独占副号桌面上补发。原群、原件和原引用都不可替换。"""
    with tasks.database(home) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT p.*,j.event,j.state,j.asset,j.sha,j.size FROM photo_replies p
            JOIN jobs j USING(id) WHERE p.id=? AND p.status='blocked' AND j.state='done'
            AND j.kind='image' AND j.asset='image' AND NOT EXISTS
            (SELECT 1 FROM image_posts i WHERE i.id=p.id)""", (job_id,)).fetchone()
        if not row or active != (row["gid"], row["title"], row["nickname"]) or binding(row["gid"]) != active:
            raise PermissionError("没有可补发的本群图片")
        event = row["gid"] + "\0" + json.loads(row["anchor"])["id"]
        if hashlib.sha256(event.encode()).hexdigest() != row["event"]:
            raise PermissionError("原提问不匹配")
        db.execute("UPDATE photo_replies SET status='unknown' WHERE id=?", (job_id,))
    return _deliver(home, row, active, exchange, binding)


def _deliver(home, chosen, active, exchange, binding):
    status, echo, stage = "blocked", None, "asset"
    try:
        req = dict(op="photo_reply", title=active[1], anchor=json.loads(chosen["anchor"]), expires=time.time()+22)
        if chosen["state"] == "done":
            if chosen["asset"] != "image":
                raise ValueError
            handle, mime = media_store.open_original(home, chosen["sha"], chosen["size"], "image")
            with handle:
                if mime != "image/png":
                    raise ValueError
                req.update(png=base64.b64encode(handle.read()).decode("ascii"), sha=chosen["sha"])
        elif not chosen["src_sha"]:
            req["missing_image"] = True
        stage = "binding"
        if binding(active[0]) != active:
            return status
        status, stage = "unknown", "exchange"
        result = submit_reply(exchange, req, lambda: binding(active[0]) == active)
        stage = result.get("stage") or "receipt"
        if result.get("status") == "blocked":
            status = "blocked"
        elif result.get("status") == "sent" and result.get("reply_to") == req["anchor"]["id"]:
            status = "sent" if "png" in req else "notified"
            echo = result.get("event_id")
        return status
    finally:
        with tasks.database(home) as db:
            db.execute("UPDATE photo_replies SET status=? WHERE id=?", (status, chosen["id"]))
            if status == "sent" and echo:
                db.execute("""INSERT INTO image_posts(id,gid,title,echo,sent)
                              VALUES(?,?,?,?,?)""", (chosen["id"], active[0], active[1], echo, int(time.time())))
        print("图片引用回群", status, stage if re.fullmatch(r"[a-z_.]{1,48}", str(stage)) else "other", flush=True)


def _archived(home, job):
    from . import live, mac_media, postgres, quote_sync
    anchor = json.loads(job["anchor"])
    local, title, nickname = job["gid"], job["title"], job["nickname"]
    if (hashlib.sha256((local + "\0" + anchor["id"]).encode()).hexdigest() != job["event"]
            or not allowed(job["prompt"])):
        return None
    with inbox._open(home) as (db, state):
        if not state or live.binding(db, local) != (local, title, nickname):
            return None
    with closing(postgres.Archive(readonly=True)) as archive:
        row = quote_sync.photo(archive, local, title, anchor, job["prompt"], nickname)
        if row:
            original = mac_media.lookup(home, [row]).get(row[0])
            if "src_sha" in job.keys() and job["src_sha"]:
                original = dict(kind="image", sha=job["src_sha"], size=job["src_size"])
            parent = None
            if anchor.get("image_author") in (nickname, ASSISTANT_NAME):
                parent = image_versions.published(home, archive, local, title, row, original)
            if parent:
                media_store.open_original(home, parent["sha"], parent["size"], "image")[0].close()
                return dict(kind="image", sha=parent["sha"], size=parent["size"], parent=parent["id"])
            if original and original["kind"] == "image":
                media_store.open_original(home, original["sha"], original["size"], "image")[0].close()
                return original


def resolve_waiting(home):
    """只有实时新请求能等待归档，后台同步不会创建任务。等待不占微信收发线程。"""
    with tasks.database(home) as db:
        pending = db.execute("""SELECT j.id,j.created,j.event,j.prompt,j.src_sha,j.src_size,p.gid,p.title,p.nickname,p.anchor
            FROM photo_replies p JOIN jobs j USING(id)
            WHERE p.status='awaiting' AND j.state='queued' ORDER BY j.created LIMIT 8""").fetchall()
    for job in pending:
        original = None
        age = max(0.0, time.time() - job["created"])
        if age < 180:
            try:
                original = _archived(home, job)
            except Exception as exc:
                print("引用归档核验暂不可用", type(exc).__name__, flush=True)
            if not original and (not job["src_sha"] or age < 60):
                continue
        if not original and job["src_sha"]:
            original = dict(sha=job["src_sha"], size=job["src_size"])
        with tasks.database(home) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("UPDATE photo_replies SET status='waiting' WHERE id=? AND status='awaiting'",
                              (job["id"],)).rowcount:
                continue
            if original:
                reason = review(job["prompt"])
                db.execute("""UPDATE jobs SET src_sha=?,src_size=?,parent=?,answer=NULL,state=?,reason=? WHERE id=?""",
                           (original["sha"], original["size"], original.get("parent"),
                            "pending" if reason else "queued", reason, job["id"]))
            else:
                db.execute("UPDATE jobs SET state='failed',finished=?,answer=? WHERE id=?",
                           (int(time.time()), "未能核实本群所引用的完整图片，没有提交修图。", job["id"]))
