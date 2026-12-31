"""只读导入 ChatLab JSON / JSONL。目录为一次提交，任何会话出错则全批回滚。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from collections import defaultdict
from pathlib import Path

from .chunks import rebuild
from . import importers, postgres

_PLACEHOLDERS = {"UNKNOWN", "SYSTEM", "NULL", "0", "-1"}
# 已认领的同一条主号媒体若仍然只有占位，保留经副号获得的说明。正式正文始终优先。
_MEDIA_BODY = """CASE WHEN messages.type=excluded.type AND messages.type IN (1,3)
    AND messages.sender_id=excluded.sender_id AND excluded.content IN ('','[图片]','[视频]')
    AND substr(messages.content,1,9) IN ('[图片·机器识别]','[视频·机器识别]')
    THEN messages.content ELSE excluded.content END"""
_UPSERT = f"""
INSERT INTO messages(account_id,group_id,message_id,sender_id,sender_name,account_name,
                     group_nickname,timestamp,type,content,reply_to,position,observed_at)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(account_id,group_id,message_id) DO UPDATE SET
    sender_id=excluded.sender_id, sender_name=excluded.sender_name,
    account_name=excluded.account_name, group_nickname=excluded.group_nickname,
    timestamp=excluded.timestamp, type=excluded.type, content={_MEDIA_BODY},
    reply_to=excluded.reply_to, observed_at=excluded.observed_at
WHERE excluded.observed_at>=messages.observed_at
  AND (messages.sender_id,messages.account_name,messages.group_nickname,
       messages.timestamp,messages.type,messages.content,messages.reply_to)
   IS DISTINCT FROM (excluded.sender_id,excluded.account_name,excluded.group_nickname,
           excluded.timestamp,excluded.type,{_MEDIA_BODY},excluded.reply_to)
"""


def _id(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        raise ValueError("ChatLab 标识缺失，停止导入以免错误合并")
    return str(value)


def _seconds(value) -> int:
    ts = int(value)
    if ts > 100_000_000_000:
        ts //= 1000
    if not 0 <= ts < 253402300800:
        raise ValueError("ChatLab 时间戳超出范围")
    return ts


def _paths(root: Path):
    # 仅遍历指定导出目录，绝不跟随软链到其他目录。
    if (root.is_symlink() or not root.is_dir()
            or any("xwechat_backup" in part.lower() for part in root.resolve().parts)):
        raise ValueError("需要一个实际存在的导出目录")

    def fail(exc):
        raise ValueError("无法完整读取导出目录") from None

    for base, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = sorted(name for name in dirs if name not in ("media", "avatars")
                         and "xwechat_backup" not in name.lower()
                         and not (Path(base) / name).is_symlink())
        for name in sorted(files):
            if name.lower().endswith((".json", ".jsonl")):
                path = Path(base) / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("导出目录包含非普通 JSON 文件")
                yield path


def _read(path: Path):
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        before = os.fstat(stream.fileno())
        data = stream.read()
        after = os.fstat(stream.fileno())
    if before.st_mtime_ns != after.st_mtime_ns or len(data) != after.st_size:
        raise ValueError("导出文件仍在变化，请在导出完成后重试")
    return data, int(after.st_mtime)


def _document(raw, suffix):
    try:
        if suffix == ".jsonl":
            return _jsonl(raw)
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("JSON 无法解析，未提交本批次") from None
    if not isinstance(data, dict):
        raise ValueError("需要 ChatLab JSON 对象")
    return data


def _jsonl(raw):
    doc = None
    for line in io.BytesIO(raw):
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("无效 ChatLab 记录")
        kind = record.pop("_type", None)
        if doc is None and kind == "header":
            doc = dict(record, members=[], messages=[])
        elif doc is not None and kind in {"member", "message"}:
            doc[kind + "s"].append(record)
        else:
            raise ValueError("无法识别 ChatLab 逐行格式")
    if doc is None:
        raise ValueError("缺少 ChatLab 头")
    return doc


def _is_manifest(doc):
    return "chatlab" not in doc and {"formats", "account_id", "conversation_id"} <= doc.keys()


def _private_id(path, paths):
    # 私聊无 ID 时只允许“同一目录、一个会话、一个清单”的无歧义绑定。
    siblings = [p for p in paths if p.parent == path.parent and p != path]
    if len(siblings) != 1 or siblings[0].suffix.lower() != ".json":
        raise ValueError("私聊缺少唯一清单")
    raw, _ = _read(siblings[0])
    manifest = _document(raw, ".json")
    if not _is_manifest(manifest):
        raise ValueError("私聊缺少唯一清单")
    gid = _id(manifest["conversation_id"])
    if gid.endswith("@chatroom"):
        raise ValueError("私聊清单与群聊 ID 冲突")
    return gid


def _messages(rows, key, observed, members, aliases):
    seen = set()
    for pos, row in enumerate(rows):
        mid = _id(row.get("platformMessageId"))
        if mid in seen:
            raise ValueError("单份导出存在重复消息 ID，停止合并")
        seen.add(mid)
        sid = _id(row.get("sender") or "UNKNOWN")
        name = row.get("accountName") or ""
        nick = row.get("groupNickname") or ""
        text = row.get("content") or ""
        if not all(isinstance(x, str) for x in (name, nick, text)):
            raise ValueError("消息字段类型异常")
        if sid.upper() not in _PLACEHOLDERS:
            members.setdefault(sid, (name, nick))
            if name:
                aliases.add((sid, "accountName", name))
            if nick:
                aliases.add((sid, "groupNickname", nick))
        reply = row.get("replyToMessageId")
        yield (*key, mid, sid, nick or name or sid, name, nick, _seconds(row["timestamp"]),
               int(row["type"]), text, _id(reply) if reply else None, pos, observed)


def _identities(conn, key, members, aliases, observed):
    conn.executemany("INSERT INTO people(account_id,sender_id) VALUES(?,?) ON CONFLICT DO NOTHING",
                     ((key[0], sid) for sid in members))
    conn.executemany("""
        INSERT INTO members VALUES(?,?,?,?,?,?)
        ON CONFLICT(account_id,group_id,sender_id) DO UPDATE SET
            account_name=excluded.account_name,group_nickname=excluded.group_nickname,
            observed_at=excluded.observed_at
        WHERE excluded.observed_at>=members.observed_at
    """, ((*key, sid, name, nick, observed) for sid, (name, nick) in members.items()))
    conn.executemany("""
        INSERT INTO aliases VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(account_id,group_id,sender_id,kind,name) DO UPDATE SET
            first_seen=CASE WHEN aliases.first_seen<excluded.first_seen THEN aliases.first_seen ELSE excluded.first_seen END,
            last_seen=CASE WHEN aliases.last_seen>excluded.last_seen THEN aliases.last_seen ELSE excluded.last_seen END
    """, ((*key, *a, observed, observed) for a in sorted(aliases)))


def _snapshot(conn, doc, account_id, sha, mtime, counts):
    meta = doc["meta"]
    kind = meta["type"]
    if kind not in ("group", "private") or not isinstance(doc["messages"], list):
        raise ValueError("不支持的会话格式")
    gid = _id(meta.get("groupId") or meta.get("conversationId"))
    if gid.startswith("local-") or any(str(r.get("platformMessageId")).startswith("desktop:")
                                        for r in doc["messages"]):
        raise ValueError("导出标识使用了桌面保留前缀")
    if kind == "private" and gid.endswith("@chatroom"):
        raise ValueError("私聊声明了群 ID")
    if meta.get("conversationId") and str(meta["conversationId"]) != gid:
        raise ValueError("会话标识冲突")
    key = (account_id, gid)
    observed = _seconds(doc["chatlab"].get("exportedAt") or mtime)
    old = conn.execute("SELECT kind FROM groups WHERE account_id=? AND group_id=?", key).fetchone()
    if old and old[0] != kind:
        raise ValueError("会话类型冲突，拒绝合并")
    conn.execute("""
        INSERT INTO groups VALUES(?,?,?,?,?)
        ON CONFLICT(account_id,group_id) DO UPDATE SET
            group_name=excluded.group_name,observed_at=excluded.observed_at
        WHERE excluded.observed_at>=groups.observed_at
    """, (*key, str(meta.get("name") or ""), kind, observed))

    members, aliases = {}, set()
    for member in doc.get("members", []):
        sid = _id(member["platformId"])
        if sid.upper() in _PLACEHOLDERS:
            continue
        name, nick = member.get("accountName") or "", member.get("groupNickname") or ""
        members[sid] = (name, nick)
        if name:
            aliases.add((sid, "accountName", name))
        if nick:
            aliases.add((sid, "groupNickname", nick))

    rows = doc["messages"]

    def count():
        return conn.execute(
            "SELECT count(*) FROM messages WHERE account_id=? AND group_id=? AND substr(message_id,1,8)<>'desktop:'",
            key,
        ).fetchone()[0]

    prior = count()
    changed = conn.executemany(_UPSERT, _messages(rows, key, observed, members, aliases)).rowcount
    current = count()
    inserted = current - prior
    # 相同内容在新快照仍然出现也应前移观察时间。旧快照晚到时不得覆盖新快照。
    # 范围导出仅更新本次出现的消息，且排除副号临时 desktop: 记录。
    if prior:
        update = """UPDATE messages SET observed_at=?
                    WHERE account_id=? AND group_id=? AND substr(message_id,1,8)<>'desktop:' AND observed_at<?"""
        params = (observed, *key, observed)
        if current == len(rows):
            conn.execute(update, params)
        else:
            conn.executemany(update + " AND message_id=?",
                             ((*params, _id(m["platformMessageId"])) for m in rows))
    counts["inserted"] += inserted
    counts["updated"] += changed - inserted
    counts["unchanged"] += len(rows) - changed
    _identities(conn, key, members, aliases, observed)
    conn.execute("INSERT INTO imports VALUES(?,?,?,?,?)", (*key, sha, observed, len(rows)))
    return gid, bool(changed)


def import_directory(conn: sqlite3.Connection, directory: str | Path,
                     account_id: str = "main") -> dict:
    """按文件校验和跳过重跑，按来源、会话和消息 ID 合并变更及补录，未出现不等于删除。"""
    account_id = _id(account_id)
    counts = dict(files=0, skipped_files=0, inserted=0, updated=0, unchanged=0)
    dirty = set()
    manifests = defaultdict(set)
    conversations = defaultdict(set)
    paths = list(_paths(Path(directory)))
    with conn:
        conn.execute("INSERT INTO accounts(account_id) VALUES(?) ON CONFLICT DO NOTHING", (account_id,))
        for path in paths:
            raw, mtime = _read(path)
            sha = hashlib.sha256(raw).hexdigest()
            old = conn.execute("SELECT row_count,group_id FROM imports WHERE account_id=? AND file_sha256=?",
                               (account_id, sha)).fetchone()
            if old:
                conversations[path.parent].add(old["group_id"])
                counts["files"] += 1
                counts["skipped_files"] += 1
                counts["unchanged"] += old["row_count"]
                del raw
                continue
            doc = _document(raw, path.suffix.lower())
            del raw
            if _is_manifest(doc):
                manifests[path.parent].add(_id(doc["conversation_id"]))
                digest = hashlib.sha256(_id(doc["account_id"]).encode()).hexdigest()
                if conn.execute("""
                    UPDATE accounts SET source_hash=?
                    WHERE account_id=? AND (source_hash IS NULL OR source_hash=?)
                """, (digest, account_id, digest)).rowcount != 1:
                    raise ValueError("清单来自不同账号，请分开导入")
                continue
            doc = importers.normalize(doc, mtime)
            try:
                meta = doc["meta"]
                if (meta.get("type") == "private" and not meta.get("groupId")
                        and not meta.get("conversationId")):
                    # 不能用可修改、可重复的昵称生成会话主键。
                    meta["conversationId"] = _private_id(path, paths)
                gid, changed = _snapshot(conn, doc, account_id, sha, mtime, counts)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                raise ValueError("ChatLab 字段或消息标识异常，已回滚") from None
            del doc
            conversations[path.parent].add(gid)
            counts["files"] += 1
            if changed:
                dirty.add(gid)
        if not counts["files"]:
            raise ValueError("导出目录中未发现 ChatLab JSON")
        if any(conversations[folder] != ids for folder, ids in manifests.items()):
            raise ValueError("清单与同目录会话不一致，已回滚")
        if dirty and account_id == "main" and isinstance(conn, postgres.Archive):
            from .relay import reconcile
            reconcile(conn, dirty)
        for gid in sorted(dirty):
            rebuild(conn, account_id, gid)
        for table in ("groups", "messages", "people", "chunks"):
            counts[table] = conn.execute(f"SELECT count(*) FROM {table} WHERE account_id=?",
                                         (account_id,)).fetchone()[0]
    return counts
