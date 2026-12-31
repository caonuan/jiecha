"""微信头像采集队列、本地高清存储与视觉描述查询。严格按本群隔离，仅保存脱敏后的画面说明。"""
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
import tempfile
import time

from . import inbox, media_spool, media_store, safety

SPOOL = media_spool.SPOOL
MAX_AVATAR_BYTES = 16 * 1024**2
SELF_SCOPE = "self"
SELF_SENDER = "self"
THUMB_HEX_LEN = 192  # 8x8 RGB 每通道 4-bit 量化（64*3=192 hex nibbles）
THUMB_CHANGE_THRESHOLD = 1.2

SCHEMA = """
CREATE TABLE IF NOT EXISTS desktop_avatars(
  scope TEXT NOT NULL, local_gid TEXT NOT NULL, sender TEXT NOT NULL,
  aliases TEXT NOT NULL DEFAULT '[]', thumb TEXT NOT NULL DEFAULT '',
  token TEXT, sha TEXT NOT NULL, bytes INTEGER NOT NULL,
  width INTEGER DEFAULT 0, height INTEGER DEFAULT 0,
  status TEXT NOT NULL, attempts INTEGER DEFAULT 0,
  updated REAL NOT NULL, due REAL NOT NULL, description TEXT, detail TEXT,
  PRIMARY KEY(scope, sender)
);
CREATE INDEX IF NOT EXISTS avatar_due ON desktop_avatars(status, due);
"""


def exists(db):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='desktop_avatars' AND type='table'"
    ).fetchone())


def valid_thumb(value):
    return isinstance(value, str) and len(value) == THUMB_HEX_LEN and bool(re.fullmatch(r"[0-9a-f]{192}", value))


def thumb_distance(a, b):
    """计算两枚 8x8 量化缩略图签名的平均通道绝对差（0.0~15.0）。"""
    if not (valid_thumb(a) and valid_thumb(b)):
        return 15.0
    total = 0
    for ca, cb in zip(a, b):
        total += abs(int(ca, 16) - int(cb, 16))
    return total / THUMB_HEX_LEN


def same_thumb(a, b, threshold=THUMB_CHANGE_THRESHOLD):
    return thumb_distance(a, b) <= threshold


def _valid_stamp(value):
    return media_spool.valid_stamp(value)


def _check_file(f):
    media_spool.check_file(f, max_bytes=MAX_AVATAR_BYTES, label="头像交接")
    for dim in ("width", "height"):
        val = f.get(dim, 0)
        if type(val) is not int or not 0 <= val <= 16384:
            raise ValueError("头像尺寸字段错误")


def _clean_aliases(sender, aliases):
    out = []
    seen = set()
    raw = [sender.removeprefix("display:") if sender.startswith("display:") else sender, *(aliases or ())]
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if (not name or len(name) > 128 or "\x00" in name
                or any(ord(ch) < 32 for ch in name)
                or safety.untrusted(name)):
            continue
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            out.append(name)
        if len(out) >= 8:
            break
    return out


def path_for(spool, token):
    return media_spool.path_for(spool, "wx-avatar-", token)


def _unlink_spool(spool, token):
    media_spool.unlink_spool(spool, "wx-avatar-", token)


def enqueue_self(db, file_info, now, *, spool=None):
    """登记或更新助手自己的高清头像。SHA 未变且已完成时直接跳过识别。"""
    spool = SPOOL if spool is None else spool
    _check_file(file_info)
    if not _valid_stamp(now):
        raise ValueError("头像时间戳非法")
    sha = file_info["sha"]
    token = file_info["token"]
    existing = db.execute(
        "SELECT sha,status,token,description FROM desktop_avatars WHERE scope=? AND sender=?",
        (SELF_SCOPE, SELF_SENDER),
    ).fetchone()
    if existing and existing["sha"] == sha and existing["status"] == "ready" and existing["description"]:
        with db:
            db.execute(
                "UPDATE desktop_avatars SET updated=?,width=?,height=? WHERE scope=? AND sender=?",
                (now, file_info.get("width", 0), file_info.get("height", 0), SELF_SCOPE, SELF_SENDER),
            )
        _unlink_spool(spool, token)
        return "unchanged"
    old_token = existing["token"] if existing else None
    with db:
        db.execute(
            """INSERT INTO desktop_avatars
               (scope,local_gid,sender,aliases,thumb,token,sha,bytes,width,height,status,attempts,updated,due,description,detail)
               VALUES(?,?,?,?,?,?,?,?,?,?,'pending',0,?,?,NULL,NULL)
               ON CONFLICT(scope,sender) DO UPDATE SET
                 token=excluded.token, sha=excluded.sha, bytes=excluded.bytes,
                 width=excluded.width, height=excluded.height, status='pending',
                 attempts=0, updated=excluded.updated, due=excluded.due,
                 description=NULL, detail=NULL""",
            (SELF_SCOPE, SELF_SCOPE, SELF_SENDER, "[]", "", token, sha, file_info["size"],
             file_info.get("width", 0), file_info.get("height", 0), now, now),
        )
    if old_token and old_token != token:
        _unlink_spool(spool, old_token)
    return "pending"


def enqueue(db, local_gid, sender, aliases, thumb, file_info, now, *, spool=None):
    """登记或更新本群某成员的头像。仅在同群内按 SHA 复用已有识别结果，绝不跨群复用。"""
    spool = SPOOL if spool is None else spool
    _check_file(file_info)
    if not _valid_stamp(now):
        raise ValueError("头像时间戳非法")
    if (not isinstance(sender, str) or not sender.startswith("display:")
            or not sender[8:].strip() or len(sender) > 136 or "\x00" in sender):
        raise ValueError("头像发送人无效")
    if thumb and not valid_thumb(thumb):
        thumb = ""
    scope = inbox._scope(local_gid)
    sha = file_info["sha"]
    token = file_info["token"]
    alias_json = json.dumps(_clean_aliases(sender, aliases), ensure_ascii=False)
    existing = db.execute(
        "SELECT sha,status,token,description,aliases FROM desktop_avatars WHERE scope=? AND sender=?",
        (scope, sender),
    ).fetchone()
    if existing:
        try:
            prev_aliases = json.loads(existing["aliases"] or "[]")
        except (ValueError, TypeError):
            prev_aliases = []
        alias_json = json.dumps(_clean_aliases(sender, [*(aliases or ()), *prev_aliases]), ensure_ascii=False)
    if existing and existing["sha"] == sha and existing["status"] == "ready" and existing["description"]:
        with db:
            db.execute(
                """UPDATE desktop_avatars SET aliases=?,thumb=CASE WHEN ?<>'' THEN ? ELSE thumb END,
                   width=?,height=?,updated=? WHERE scope=? AND sender=?""",
                (alias_json, thumb, thumb, file_info.get("width", 0), file_info.get("height", 0), now, scope, sender),
            )
        _unlink_spool(spool, token)
        return "unchanged"
    # 同群内若已有完全相同 SHA 的已识别头像（如改名或撞图），直接复用同群说明，省一次视觉推理。
    same_room = db.execute(
        """SELECT description,detail FROM desktop_avatars
           WHERE scope=? AND sha=? AND status='ready' AND description IS NOT NULL LIMIT 1""",
        (scope, sha),
    ).fetchone()
    old_token = existing["token"] if existing else None
    if same_room:
        with db:
            db.execute(
                """INSERT INTO desktop_avatars
                   (scope,local_gid,sender,aliases,thumb,token,sha,bytes,width,height,status,attempts,updated,due,description,detail)
                   VALUES(?,?,?,?,?,NULL,?,?,?,?,'ready',0,?,?,?,?)
                   ON CONFLICT(scope,sender) DO UPDATE SET
                     aliases=excluded.aliases,
                     thumb=CASE WHEN excluded.thumb<>'' THEN excluded.thumb ELSE desktop_avatars.thumb END,
                     token=NULL, sha=excluded.sha, bytes=excluded.bytes,
                     width=excluded.width, height=excluded.height, status='ready',
                     attempts=0, updated=excluded.updated, due=excluded.due,
                     description=excluded.description, detail=excluded.detail""",
                (scope, local_gid, sender, alias_json, thumb, sha, file_info["size"],
                 file_info.get("width", 0), file_info.get("height", 0), now, now,
                 same_room["description"], same_room["detail"] or "reused"),
            )
        _unlink_spool(spool, token)
        if old_token:
            _unlink_spool(spool, old_token)
        return "reused"
    with db:
        db.execute(
            """INSERT INTO desktop_avatars
               (scope,local_gid,sender,aliases,thumb,token,sha,bytes,width,height,status,attempts,updated,due,description,detail)
               VALUES(?,?,?,?,?,?,?,?,?,?,'pending',0,?,?,NULL,NULL)
               ON CONFLICT(scope,sender) DO UPDATE SET
                 aliases=excluded.aliases,
                 thumb=CASE WHEN excluded.thumb<>'' THEN excluded.thumb ELSE desktop_avatars.thumb END,
                 token=excluded.token, sha=excluded.sha, bytes=excluded.bytes,
                 width=excluded.width, height=excluded.height, status='pending',
                 attempts=0, updated=excluded.updated, due=excluded.due,
                 description=NULL, detail=NULL""",
            (scope, local_gid, sender, alias_json, thumb, token, sha, file_info["size"],
             file_info.get("width", 0), file_info.get("height", 0), now, now),
        )
    if old_token and old_token != token:
        _unlink_spool(spool, old_token)
    return "pending"


def known_state(db, local_gid, *, now=None):
    """返回助手自身已登记 SHA 以及本群已采集成员的缩略图列表（含 24h 失败冷却，防止反复点击重采风暴）。"""
    if not exists(db):
        return "", {}, []
    now = time.time() if now is None else float(now)
    fail_cutoff = now - 86400.0
    self_row = db.execute(
        "SELECT sha,status,updated FROM desktop_avatars WHERE scope=? AND sender=?",
        (SELF_SCOPE, SELF_SENDER),
    ).fetchone()
    self_sha = (
        self_row["sha"]
        if self_row and (self_row["status"] in ("ready", "pending")
                         or (self_row["status"] == "failed" and float(self_row["updated"] or 0) >= fail_cutoff))
        else ""
    )
    scope = inbox._scope(local_gid)
    by_sender = {}
    thumbs = []
    for row in db.execute(
        """SELECT sender,aliases,thumb,status,updated FROM desktop_avatars
           WHERE scope=? AND (status IN ('ready','pending') OR (status='failed' AND updated>=?))""",
        (scope, fail_cutoff),
    ):
        thumb = row["thumb"] or ""
        if thumb:
            thumbs.append(thumb)
            name = row["sender"].removeprefix("display:")
            by_sender[name.casefold()] = thumb
            try:
                for alias in json.loads(row["aliases"] or "[]"):
                    if isinstance(alias, str) and alias.strip():
                        by_sender[alias.strip().casefold()] = thumb
            except (ValueError, TypeError):
                pass
    return self_sha, by_sender, thumbs


def needs_capture(thumb, sender, by_sender, known_thumbs):
    """判断一条可见入站头像是否需要发起空闲高清采集（未见过，或已知成员更换了头像）。"""
    if not valid_thumb(thumb):
        return False
    clean_sender = (sender or "").removeprefix("display:").strip()
    if clean_sender:
        stored = by_sender.get(clean_sender.casefold())
        if stored:
            return not same_thumb(thumb, stored)
        # 成员名已明确但尚未入库，发起采集（即便和群里别人撞图也会复用同群 SHA）。
        return True
    # 暂未点开读取发言人时，只要缩略图匹配本群任意已采头像就直接跳过，零多余点击。
    return not any(same_thumb(thumb, known) for known in known_thumbs)


def materialize(spool, job, out):
    """安全校验并拷贝副号交付的头像文件到临时目录，拒绝软链、越权与摘要不符。"""
    expected_scope = SELF_SCOPE if job["sender"] == SELF_SENDER else inbox._scope(job["local_gid"])
    if job["scope"] != expected_scope:
        raise ValueError("头像作用域不符")
    p = path_for(spool, job["token"])
    digest = hashlib.sha256()
    with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        s = os.fstat(src.fileno())
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_nlink != 1
                or s.st_size != job["bytes"] or not 0 < s.st_size <= MAX_AVATAR_BYTES):
            raise ValueError("头像临时文件属性异常")
        with out.open("xb") as f:
            while chunk := src.read(1024 * 1024):
                if src.tell() > s.st_size:
                    raise ValueError
                digest.update(chunk)
                f.write(chunk)
    if digest.hexdigest() != job["sha"]:
        raise ValueError("头像摘要不符")


def _encode_jpeg(path):
    """在 prlimit 沙箱内用 ffmpeg 将任意合法图片规范为 <=768px JPEG，供视觉模型稳定读取。"""
    from . import media_decode
    with path.open("rb") as f:
        header = f.read(16)
    if not (header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")) or header[8:12] == b"WEBP"):
        raise ValueError("非支持图片格式")
    scale = "scale=w='min(iw,768)':h='min(ih,768)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    frame = media_decode._command(
        "ffmpeg",
        ["-threads", "2", "-i", str(path), "-an", "-sn", "-dn",
         "-filter_threads", "1", "-vf", scale, "-frames:v", "1",
         "-c:v", "mjpeg", "-q:v", "3", "-threads", "1", "-f", "image2pipe", "pipe:1"],
    )
    if not frame.startswith(b"\xff\xd8\xff") or len(frame) > 4 * 1024**2:
        raise ValueError("头像转码失败")
    return frame


def cleanup(queue, spool=None):
    """清理超时的 wx-avatar-* 孤儿交接文件。"""
    spool = SPOOL if spool is None else spool
    if not exists(queue):
        return
    pending = {
        row[0] for row in queue.execute(
            "SELECT token FROM desktop_avatars WHERE status='pending' AND token IS NOT NULL"
        )
    }
    media_spool.cleanup_prefix(spool, "wx-avatar-", pending)


def work(queue, home, spool=None):
    """供后台媒体进程空闲时执行 1 条待识别头像，绝不抢占聊天图片/视频优先级。"""
    spool = SPOOL if spool is None else spool
    if not exists(queue):
        return False
    cur = queue.execute(
        """SELECT * FROM desktop_avatars WHERE status='pending' AND due<=?
           ORDER BY (sender=?) DESC, updated LIMIT 1""",
        (time.time(), SELF_SENDER),
    )
    row = cur.fetchone()
    if not row:
        return False
    from . import autonomous, models
    job = dict(zip([v[0] for v in cur.description], row))
    key = (job["scope"], job["sender"])
    status = "ready"
    desc = None
    detail = "vision"
    try:
        with tempfile.TemporaryDirectory(prefix="wx-avatar-") as tmp:
            source = Path(tmp) / "avatar"
            try:
                materialize(spool, job, source)
            except FileNotFoundError:
                import shutil
                with media_store.verified(home, job["sha"], job["bytes"]) as src, source.open("xb") as out:
                    shutil.copyfileobj(src, out)
            try:
                media_store.save(home, source, job["sha"], job["bytes"])
            except (OSError, ValueError):
                with queue:
                    queue.execute(
                        "UPDATE desktop_avatars SET due=?,detail='storage_error' WHERE scope=? AND sender=? AND status='pending'",
                        (time.time() + 60, *key),
                    )
                return True
            frame = _encode_jpeg(source)
            with autonomous.budget(35):
                text = models.vision_avatar(frame).strip()
            text = re.sub(r"\s+", " ", text)[:220]
            if not text or safety.untrusted(text) or safety.violation(text, request=True):
                raise ValueError("头像描述未通过安全校验")
            desc = text
            detail = f"{job.get('width', 0)}x{job.get('height', 0)}"
    except sqlite3.OperationalError:
        raise
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS):
            with queue:
                queue.execute(
                    "UPDATE desktop_avatars SET due=?,detail='storage_error' WHERE scope=? AND sender=? AND status='pending'",
                    (time.time() + 60, *key),
                )
            return True
        detail = type(exc).__name__
        status = "failed" if job["attempts"] >= 2 or isinstance(exc, (FileNotFoundError, ValueError, PermissionError)) else "pending"
    with queue:
        queue.execute(
            """UPDATE desktop_avatars SET attempts=attempts+1, status=?, description=?, detail=?,
               due=?, token=CASE WHEN ?<>'pending' THEN NULL ELSE token END
               WHERE scope=? AND sender=? AND status='pending' AND sha=?""",
            (status, desc, detail, time.time() + 15, status, *key, job["sha"]),
        )
    if status != "pending" and job.get("token"):
        _unlink_spool(spool, job["token"])
    kind_tag = "自身头像" if job["sender"] == SELF_SENDER else "群友头像"
    print("头像识别", kind_tag, status, detail, flush=True)
    return True


def load_for_group(home, local_gid):
    """只读读取助手自身头像与本群已识别成员头像，供首轮提示词零延迟预加载。"""
    result = {"self": "", "members": []}
    if not home:
        return result
    try:
        with inbox._open(Path(home)) as (db, state):
            if db is None or not exists(db):
                return result
            self_row = db.execute(
                "SELECT description FROM desktop_avatars WHERE scope=? AND sender=? AND status='ready'",
                (SELF_SCOPE, SELF_SENDER),
            ).fetchone()
            if self_row and self_row["description"]:
                result["self"] = self_row["description"]
            if local_gid:
                scope = inbox._scope(local_gid)
                for row in db.execute(
                    """SELECT sender,aliases,description,updated FROM desktop_avatars
                       WHERE scope=? AND status='ready' AND description IS NOT NULL
                       ORDER BY updated DESC""",
                    (scope,),
                ):
                    try:
                        aliases = json.loads(row["aliases"] or "[]")
                    except (ValueError, TypeError):
                        aliases = []
                    result["members"].append(dict(
                        sender=row["sender"].removeprefix("display:"),
                        aliases=aliases,
                        description=row["description"],
                        updated=row["updated"],
                    ))
    except sqlite3.Error:
        return result
    return result
