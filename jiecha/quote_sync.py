"""按已固定群中的平台回复关系核实桌面引文。只读候选，不按最近一张图片猜测。"""
from __future__ import annotations

from collections import Counter, defaultdict
import re

from . import dialogue, media, profiles, relay

WINDOW = 10


def _names(db, gid):
    owners = defaultdict(set)
    for sid, person in profiles._roster(db, gid).items():
        if sid != "UNKNOWN":
            for name in person["aliases"]:
                owners[name].add(sid)
    return owners


def binding(db, local, gid, title):
    return relay._verified(local, gid, title) and bool(db.execute("""
        SELECT 1 FROM desktop_groups d JOIN groups g ON g.group_id=d.main_gid
          AND g.account_id='main' AND g.kind='group' AND g.group_name=d.title
        WHERE d.local_gid=? AND d.main_gid=? AND d.title=?""", (local, gid, title)).fetchone())


def _key(text):
    return relay._normal(text).partition("\n引用：")[0].strip()


def _parent(author, label, row, owners):
    # 有父消息编号时才比较引用内容。图片和视频不从标签、作者或时间反查文件。
    pid, sid, typ, content, stamp = row
    if not pid or not re.fullmatch(r"[1-9][0-9]{0,19}", pid) or owners[author] != {sid}:
        return False
    kind = media.REFERENCE_TYPES.get(label.lower())
    if kind:
        return typ == media.TYPES[kind]
    return typ in (0, 25) and bool(_key(label)) and _key(label) == _key(content)


def pairs(db, local, gid, title, *, after=0):
    if not binding(db, local, gid, title):
        return []
    # 先保留已被认领的竞争候选。不能因为另一条先完成对账，就把原本歧义的消息当唯一。
    rows = db.execute("""
        SELECT p.id,p.timestamp,p.sender_name,p.content,p.reply_to,
               m.id,m.timestamp,m.sender_id,m.content,m.type,used.event_id,
               parent.message_id,parent.sender_id,parent.type,parent.content,parent.timestamp
        FROM desktop_events e JOIN messages p ON e.message_row=p.id
        JOIN messages m ON m.account_id='main' AND m.group_id=p.group_id
          AND m.timestamp BETWEEN p.timestamp-? AND p.timestamp+?
          AND m.type IN (0,25) AND left(m.message_id,8)<>'desktop:'
        LEFT JOIN desktop_events used ON used.message_row=m.id
        LEFT JOIN messages parent ON parent.account_id='main' AND parent.group_id=m.group_id
          AND parent.message_id=m.reply_to
        WHERE e.local_gid=? AND e.provisional AND p.account_id='main' AND p.group_id=?
          AND p.type IN (0,25) AND left(p.message_id,8)='desktop:' AND strpos(p.content,chr(10))>0
        """, (WINDOW, WINDOW, local, gid))
    owners = _names(db, gid)
    options, copies = defaultdict(list), Counter()
    for row in rows:
        pid, _, name, raw, _, mid, _, sid, body = row[:9]
        text, quote = dialogue.split_quote(raw)
        if not quote or not text or owners[name] != {sid} or relay._normal(text) != _key(body):
            continue
        options[pid].append((row, quote))
        copies[mid] += 1
    result = []
    for pid, choices in options.items():
        if pid <= after or len(choices) != 1:
            continue
        row, quote = choices[0]
        mid, ts, _, _, typ, assigned = row[5:11]
        if typ != 25 or assigned or copies[mid] != 1 or not _parent(*quote, row[11:], owners):
            continue
        if row[15] > ts or (row[4] and row[4] != row[11]):
            continue
        result.append((pid, mid, None, abs(row[1]-ts)))
    return result


def photo(db, local, title, anchor, prompt, nickname):
    """只沿已认领的入站事件和本群正式父消息取图。没有已对账的事件时等待。"""
    from . import live, photo_edit
    row = db.execute("""
        SELECT m.group_id,m.sender_id,m.content,p.sender_id,p.id,p.message_id
        FROM desktop_events e JOIN desktop_groups d USING(local_gid)
        JOIN messages m ON m.id=e.message_row AND m.group_id=d.main_gid AND m.account_id='main'
        JOIN messages p ON p.account_id=m.account_id AND p.group_id=m.group_id AND p.message_id=m.reply_to
        WHERE e.local_gid=? AND e.event_id=? AND NOT e.provisional AND m.type=25 AND p.type=1
          AND p.timestamp<=m.timestamp AND left(m.message_id,8)<>'desktop:'""",
        (local, anchor["id"])).fetchone()
    if not row:
        return None
    gid, sid, body, author, mid, platform = row
    if not binding(db, local, gid, title) or not re.fullmatch(r"[1-9][0-9]{0,19}", platform):
        return None
    owners = _names(db, gid)
    if owners[anchor["name"]] != {sid} or owners[anchor["image_author"]] != {author}:
        return None
    direct = live.addressed(_key(body), nickname)
    if not direct or photo_edit.intent(direct) != prompt:
        return None
    return mid, gid, platform, 1
