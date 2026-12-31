"""同一来源、同一会话内的时间分段及 FTS5 中文分词。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata

_MAX_BYTES = 900  # 本地嵌入服务 1024 token 的保守上限，另留提示词空间
_MAX_LINES = 12
_MAX_GAP = 15 * 60
_WORDS = re.compile(r"[\u3400-\u9fff\U00020000-\U0002fa1f]+|[^\W_\u3400-\u9fff\U00020000-\U0002fa1f]+")
_HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U0002fa1f]")


def tokens(text: str) -> list[str]:
    """中文用相邻双字，字母和数字按词，避免整句被当作一个词。"""
    result = []
    for word in _WORDS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if len(word) > 1 and _HAN.match(word):
            result.extend(word[i:i + 2] for i in range(len(word) - 1))
        else:
            result.append(word)
    return result


def _lines(sender: str, body: str):
    label = sender[:32].replace("\n", " ") + "："
    width = _MAX_BYTES - len(label.encode())
    while body:
        prefix = body[:width].encode()[:width].decode("utf-8", "ignore")
        yield label + prefix
        body = body[len(prefix):]


def _segments(rows, *, gap=None):
    lines, ids = [], []
    size = last_ts = 0
    for mid, sender, ts, body in rows:
        for line in _lines(sender, body):
            width = len(line.encode())
            if lines and (ts - last_ts > (gap or _MAX_GAP) or len(lines) >= _MAX_LINES
                          or size + 1 + width > _MAX_BYTES):
                yield ids, "\n".join(lines)
                lines, ids, size = [], [], 0
            size += width + bool(lines)
            lines.append(line)
            ids.append(mid)
            last_ts = ts
    if lines:
        yield ids, "\n".join(lines)


def rebuild(conn: sqlite3.Connection, account_id: str, group_id: str, *, home=None) -> None:
    """重切变更会话。仅失效内容或所含消息发生变化的段及其向量。"""
    key = account_id, group_id
    old = dict(conn.execute(
        "SELECT fingerprint,id FROM chunks WHERE account_id=? AND group_id=?", key))
    from . import postgres
    split = account_id == "main" and isinstance(conn, postgres.Archive)
    extra = "AND left(message_id,8)<>'desktop:'" if split else ""
    rows = conn.execute(f"""
        SELECT id,sender_name,timestamp,content FROM messages
        WHERE account_id=? AND group_id=? AND content<>'' {extra}
        ORDER BY timestamp, position, id
    """, key)
    _store(conn, key, rows, old)
    if split:
        from . import conversations
        _store(conn, key, conversations.desktop_rows(conn, group_id, home=home), old, gap=300)
    conn.executemany("DELETE FROM chunks WHERE id=?", ((i,) for i in old.values()))


def append(conn, group_id, rows, *, defer=False, home=None):
    """线上只登记待刷新区间，原文已在同一事务入库。"""
    from . import conversations
    rows = [r for r in rows if r[3]]
    if not rows:
        return
    if defer:
        conversations.schedule(conn, group_id, rows)
    else:
        conversations.replace(conn, group_id, min(r[2] for r in rows), max(r[2] for r in rows), home=home)


def _store(conn, key, rows, old, *, gap=None):
    new = []
    previous = None
    for ids, text in _segments(rows, gap=gap):
        # 超长消息的多个片段可能包含完全相同的正文，保留其在消息中的序号。
        part = part + 1 if previous == ids[0] else 0
        previous = ids[0]
        packed = json.dumps(ids, separators=(",", ":"))
        signature = hashlib.sha256(f"{packed}/{part}/{text}".encode()).digest()
        if old.pop(signature, None) is not None:
            continue
        chunk_id = conn.execute("""
            INSERT INTO chunks(account_id,group_id,first_id,last_id,message_ids,content,fingerprint)
            VALUES(?,?,?,?,?,?,?) RETURNING id
        """, (*key, ids[0], ids[-1], packed, text, signature)).fetchone()[0]
        conn.execute("INSERT INTO chunk_fts(rowid,tokens) VALUES(?,?)",
                     (chunk_id, " ".join(dict.fromkeys(tokens(text)))))
        new.append(chunk_id)
    return new
