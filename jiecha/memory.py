"""本群逐条事实和更正。画像与事件分开，历史版本留档，只有当前绑定可用。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing

from . import facts, profiles, profile_samples, sharing

_SCHEMA = """CREATE TABLE IF NOT EXISTS assertions(
    group_id TEXT, sid TEXT, origin TEXT, ref TEXT, version INTEGER, field TEXT,
    topic TEXT, statement TEXT, target TEXT, author TEXT, stamp INTEGER, state TEXT,
    sources TEXT, PRIMARY KEY(group_id,sid,origin,ref,field,statement,topic)
) WITHOUT ROWID"""
_JOB = re.compile("前端|后端|全栈|程序员|工程师|开发人员|程序猿|设计师|医生|律师|教师|会计|产品经理|销售(?!额|量|部|渠道|数据|业绩|收入|目标|计划)")
_TERMS = re.compile(f"{_JOB.pattern}|{facts.FAMILY.pattern}|订婚|离婚|离异|未婚|单身|丁克|无子女|工作|学历|住在|毕业")
_REJECT = re.compile(r"^(?:其实|更正一下|纠正一下|说错了|搞错了|你搞错了|你弄错了|别瞎说)?[，, ]*"
                     r"(?:我|本人|俺)(?:的)?(?:现在|以前|根本|真的|从来|一直)?(?:没(?:有|过|做过|当过|结过)?|不是|并非|不做|不再|从未|不在|不当|未婚|不叫)")
_DUBIOUS = re.compile(r"开玩笑|游戏|虚构世界|剧本|扮演|模仿|台词|假如|要是|如果|玩梗|听说|貌似|据说|招聘|招人|好像|哈哈|可能|也许|^转发|[“「『]")
_QUESTION = re.compile(r"[?？]|(?:吗|嘛|么|吧|难道|是不是|怎么|哪里|哪有|谁说)")
_ROLE = re.compile(r"^我(?:的)?(" + facts.FAMILY.pattern + r")(?:就是|是|叫)([^，,。!！?？\n]{1,32})$")
_WORK = re.compile(r"^(?:我|本人|俺)(?:现在|目前)?(?:是|就是|做|从事|在做)(?:一?[名个位])?(" + _JOB.pattern + r")(?:开发|工作|工程师|的)?$")
_DIRECT = re.compile(r"^我(?:现在|已经|目前)?(?:有(?:一|两|二|三|\d)?个?(?:女儿|儿子|小孩|孩子)|已婚|结婚了|订婚了|离婚了)$")
_LABELS = {"confirmed": "本人自述", "denied": "本人否认", "review": "待复核", "joke": "戏谑或转述",
           "manual": "人工锁定", "inferred": "画像推测", "grounded": "逐句有依据", "retired": "缺少依据"}


def topic(word):
    if _JOB.search(word) or word == "工作":
        return "职业"
    if word in ("老婆", "妻子", "丈夫", "老公", "结婚", "已婚", "未婚", "单身", "配偶", "离婚", "离异", "订婚", "对象", "伴侣"):
        return "婚姻"
    if word in ("儿子", "女儿", "小孩", "孩子", "丁克", "无子女"):
        return "子女"
    return word


def topics(text):
    return {topic(m) for m in _TERMS.findall(text)}


def _sid(directory, person):
    return next((sid for sid, m in directory.roster.items() if person and m["person_id"] == person), None)


_DENIED_JOB = re.compile(
    r"^(?:澄清一下|说清楚|更正一下|纠正一下|其实)?[，, ]*(?:我|本人|俺)"
    r"(?:从来|以前|一直)?(?:不是|并非|从未|没(?:有)?)(?:做过?|干过?|当过?|从事过?)?"
    r"(" + _JOB.pattern + r")(?:开发|工作)?的?"
    r"(?:[，,](?:我)?(?:从来没|从未|没有)(?:做过|干过|当过|从事过)\1)?"
    r"(?:[，,]别(?:听|再传)[^。！!，,]{1,16})?[。！!]*$"
)


def requested_job(question):
    jobs = set(_JOB.findall(question))
    if len(jobs) == 1 and re.search("是不是|有没有做|曾经|以前|做过|当过|说过|是.+吗", question):
        return jobs.pop()
    return None


def denied_job(text):
    """只提取完整单一职业的第一人称否认，排除反问、转述、玩笑和转折。"""
    if (_DUBIOUS.search(text) or _QUESTION.search(text) or profile_samples.attribution_warning(text)
            or re.search("但是|其实是|后来|不过|而是|现在是", text)):
        return None
    match = _DENIED_JOB.fullmatch(text.strip())
    return match[1] if match else None


def event(directory, author, line, stamp, source, *, sid=None):
    """只解析明确句式。自称、引文、猜测、他人转述永远不能建立身份或正向关系。"""
    from .dialogue import split_quote
    own = sid or _sid(directory, directory.lookup(author).person)
    if not own or own not in directory.roster:
        return []
    text, quote = split_quote(line)
    text = text.partition("\n引用：")[0].strip()
    # “不是呢”必须有明确指向本人的引用，不能把上一条群聊猜成否认对象。
    if quote and re.fullmatch(r"(?:不[是对]|没有|没这回事|搞错了|并非如此)[呢呀啊的吧！!。 ]*", text):
        match = re.fullmatch(r"[@＠](.{1,64}?)\s+你(?:的)?(?:是|有|做|叫|在)?([^，。！？?,!\n]{1,20})[？?]", quote[1])
        if (match and _sid(directory, directory.lookup(match[1].strip()).person) == own
                and len(topics(match[2])) == 1 and not _DUBIOUS.search(quote[1])
                and not re.search(r"不|没|或者|还是|\d{6,}|地址|电话", match[2])):
            return [(own, topics(match[2]).pop(), text + "（回应“" + quote[1] + "”）",
                     "", own, int(stamp), "denied", source)]
        return []
    text = re.sub(r"^[@＠]\S{1,64}\s+", "", text).strip().rstrip("。！!")
    if not 2 <= len(text) <= 120 or not topics(text) or profiles.unsafe(text):
        return []
    doubtful = _QUESTION.search(text)
    if _DUBIOUS.search(text) or profile_samples.attribution_warning(text):
        # 只标注有事实句式的戏谑，不收录普通闲聊。
        if not (_REJECT.match(text) or _ROLE.match(text) or _WORK.match(text)):
            return []
        state = "joke"
    elif doubtful and len(text) < 50:
        state = "review"
    elif denied_job(text):
        state = "denied"
    elif (m := _REJECT.match(text)) and re.fullmatch(
            r"(?:过|一?[名个位]|做过|什么|生过|了|结过){0,3}(?:" + _TERMS.pattern +
            r")(?:开发|出身|的|工程师|了|啊|呢|呀|哦|过)*", text[m.end():]):
        state = "denied"
    elif not doubtful and (_WORK.fullmatch(text) or _DIRECT.fullmatch(text) or _ROLE.fullmatch(text)):
        state = "confirmed"
    elif re.search(r"不是|没有|并非|说错了|弄错了|搞错了", text):
        state = "review"
    else:
        return []
    target, subject = "", own
    if state == "review" and not text.startswith(("我", "本人", "俺")):
        hits = directory.targets(text)
        if len(hits) != 1 or hits[0].person is None:
            return []
        subject = _sid(directory, hits[0].person)
    if state == "confirmed" and (role := _ROLE.fullmatch(text)):
        target = _sid(directory, directory.lookup(role[2].strip()).person)
        if not target or target == own or role[1] in {"已婚", "育有", "结婚"}:
            return []
    if len(topics(text)) != 1 or re.search(r"\d{6,}|地址|电话|wxid_|身份证", text):
        return []
    return [(subject, topics(text).pop(), text, target, own, int(stamp), state, source)]


def _table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='assertions'").fetchone()


def _insert(conn, group, origin, items):
    for sid, key, text, target, author, stamp, state, source in items:
        conn.execute("INSERT OR IGNORE INTO assertions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (group, sid, origin, str(source), 0, "event", key, text, target, author,
                      stamp, state, json.dumps([source])))


def record(home, directory, origin, items):
    if items:
        with profiles._transaction(home, 0) as conn:
            conn.execute(_SCHEMA)
            _insert(conn, directory.group, origin, items)


def snapshot(conn, group, sid, version, stamp, fields, evidence, fixed, *, prior=None):
    """每一画像版本有独立快照，锁定项不转成自述。"""
    conn.execute(_SCHEMA)
    for key, value in fields.items():
        if not value:
            continue
        rows = [r for r in evidence.get(key, []) if "content" in r and "timestamp" in r]
        linked = any("points" in r for r in rows)
        # 分项画像以整条观察为单位。逗号后的例子不能继承其他观察的原话。
        for part in value.splitlines() if linked else facts.parts(value):
            relevant = [r for r in rows if part in r["points"]] if linked else rows
            matches = facts.support(part, relevant, background=key in ("background", "interests"))
            records = relevant if matches is None or (linked and not matches) else matches
            state = "manual" if key in fixed else "grounded" if matches else "inferred"
            author = sid if records and all(not x.get("mention") for x in records) else ""
            ids = [x["id"] for x in records]
            at = max((x["timestamp"] for x in records), default=stamp)
            conn.execute("INSERT OR IGNORE INTO assertions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (group, sid, "profile", str(version), version, key,
                          next(iter(sorted(topics(part))), key), part, "", author,
                          at, state, json.dumps(ids)))
    for key, old in (prior or {}).items():
        for part in facts.parts(old):
            if part.strip("，。；,;") not in fields[key] and key not in fixed:
                conn.execute("INSERT OR IGNORE INTO assertions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (group, sid, "profile", str(version), version, key, key, part, "", "",
                              stamp, "retired", "[]"))


def timeline(home, group, sid, *, local=None, now=None, version=0):
    path = profiles._path(home)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=8)) as db:
        db.execute("PRAGMA busy_timeout=8000")
        db.execute("PRAGMA trusted_schema=OFF")
        if not _table(db):
            return []
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT * FROM assertions WHERE group_id=? AND sid=? AND stamp<=?
            AND ((origin='profile' AND version=?) OR (field='event' AND origin IN (?,?)))
            ORDER BY stamp,CAST(ref AS INTEGER),ref""",
            (group, sid, int(now if now is not None else time.time()), version, group, local or group))
        items = [dict(x, until=None) for x in rows]
    return effective(items)


def effective(items):
    # 疑问和转述只发起复核。本人更新按 (成员, 主题) 关闭旧说法，防止多人同主题互相覆盖。
    newer = {}
    for item in reversed(items):
        item["until"] = None
        key = (item.get("sid", ""), item["topic"])
        if item["state"] not in ("review", "joke", "manual", "retired"):
            item["until"] = newer.get(key)
            if item["state"] in ("confirmed", "denied"):
                newer[key] = item["stamp"]
    return items


def current(db, directory, local, focus, now, stored, *, exclude=None, blocked=None):
    """复核来源与现有绑定，补齐归档任务两次扫描间的新更正。只接受原始作者。"""
    group = directory.group
    allowed = {_sid(directory, t.person) for t in focus}
    by_ref = {int(x["ref"]):x for x in stored if x["field"] == "event" and x["ref"].isdigit()}
    groups = (group,local) if local and local != group else (group,)
    marks = ",".join("?" for _ in groups)
    refs = ",".join("?" for _ in by_ref) or "NULL"
    rows = db.execute(f"""
        SELECT id,group_id,sender_id,sender_name,timestamp,content FROM messages
        WHERE account_id='main' AND group_id IN ({marks}) AND timestamp<=?
          AND type IN (0,25) AND (id IN ({refs}) OR timestamp>=?) ORDER BY timestamp,id""",
        (*groups, int(now), *by_ref, int(now)-120))
    checked = []
    rows = list(rows)
    skipped = blocked([r[0] for r in rows]) if blocked else set()
    excluded_mids = set(exclude) if isinstance(exclude, (set, list, tuple)) else ({exclude} if exclude is not None else set())
    for mid, origin, sid, name, stamp, text in rows:
        if mid in excluded_mids or mid in skipped or not topics(text) or len(text)>500:
            continue
        if sid == "UNKNOWN" and origin != local:
            continue
        for subject,key,value,target,author,at,state,ref in event(
                directory,name,text,stamp,mid,sid=None if sid=="UNKNOWN" else sid):
            if subject not in allowed:
                continue
            # 桌面昵称后来被重新绑定时，旧事件不能漂移到另一个人的档案里。
            old = by_ref.get(mid)
            if old and (old["sid"],old["author"],old["target"]) != (subject,author,target):
                continue
            checked.append(dict(sid=subject, field="event", topic=key, statement=value,target=target,
                                stamp=at, state=state, author=author, sources=json.dumps([ref])))
    return effective(checked)


_NEG_POLARITY = re.compile(r"未婚|单身|离异|离婚|没结婚|未结婚|没有结婚|没孩子|无子女|不生|丁克|不是|并非|没做|不做|转行|辞职|不再|没有|未|非")


def project(fields, fixed, items):
    denied = {r["topic"] for r in items if r["field"] == "event"
              and r["state"] == "denied" and r["until"] is None}
    confirmed = {}
    for r in items:
        if r["field"] == "event" and r["state"] == "confirmed" and r["until"] is None:
            confirmed.setdefault(r["topic"], []).append(r)

    def keep(part):
        pts = topics(part)
        if denied.intersection(pts):
            return False
        part_neg = bool(_NEG_POLARITY.search(part))
        for t in confirmed.keys() & pts:
            # 同主题有本人新确认时，联合核对主题词与肯否极性，隐藏被取代或冲突的旧推断。
            part_terms = {m for m in _TERMS.findall(part) if topic(m) == t}
            consistent = False
            for r in confirmed[t]:
                stmt = r.get("statement", "")
                if part_neg != bool(_NEG_POLARITY.search(stmt)):
                    continue
                stmt_terms = {m for m in _TERMS.findall(stmt) if topic(m) == t}
                if part_terms and stmt_terms and part_terms <= stmt_terms:
                    consistent = True
                    break
            if not consistent:
                return False
        return True

    for key in ("background", "interests", "style", "personality"):
        if key in fields and key not in fixed:
            fields[key] = "".join(p for p in facts.parts(fields[key]) if keep(p))


def public(items, roster):
    return [dict(字段=x["field"], 内容=x["statement"], 状态=_LABELS[x["state"]], 主题=x["topic"],
                 开始=x["stamp"], 结束=x["until"], 依据=json.loads(x["sources"]),
                 作者=roster.get(x["author"], {}).get("name", ""),
                 对象=roster.get(x["target"], {}).get("name", ""))
            for x in items]


def local_binding(home, db, group):
    if not isinstance(db, profiles.Archive):
        return None
    from . import inbox, relay
    with inbox._open(home) as (queue, bound):
        if not bound:
            return None
        rooms = queue.execute("SELECT gid,title,nickname FROM desktop_live UNION ALL SELECT gid,title,nickname FROM desktop_rooms").fetchall()
    matching = [gid for gid, title, nick in rooms if title and db.execute(
        "SELECT 1 FROM groups WHERE account_id='main' AND group_id=? AND group_name=? AND kind='group'",
        (group, title)).fetchone() and relay.resolve_reply_group(db, gid, title, nick, home=home) == group]
    return matching[0] if len(matching) == 1 else None


def _ensure_cursor_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS assertion_cursor(origin TEXT PRIMARY KEY,last_id INTEGER,seen_count INTEGER)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(assertion_cursor)")}
    if "seen_count" not in cols:
        conn.execute("ALTER TABLE assertion_cursor ADD COLUMN seen_count INTEGER")


def sync(home, db):
    """在归档进程增量扫本次新增原话。每次都重新核实借读关系，不改变主副号对账。"""
    from . import inbox, relay, speaker
    path = profiles._path(home)
    if not path.exists():
        return 0
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=8)) as state:
        state.execute("PRAGMA busy_timeout=8000")
        state.execute("PRAGMA trusted_schema=OFF")
        if not _table(state):
            return 0
        has_cursor = bool(state.execute("SELECT 1 FROM sqlite_master WHERE name='assertion_cursor'").fetchone())
        cols = {r[1] for r in state.execute("PRAGMA table_info(assertion_cursor)")} if has_cursor else set()
        if has_cursor and "seen_count" in cols:
            marks = {o: (lid, cnt) for o, lid, cnt in state.execute("SELECT origin,last_id,seen_count FROM assertion_cursor")}
        elif has_cursor:
            marks = {o: (lid, None) for o, lid in state.execute("SELECT origin,last_id FROM assertion_cursor")}
        else:
            marks = {}
    if not has_cursor or "seen_count" not in cols:
        with profiles._transaction(home, 0) as state:
            _ensure_cursor_table(state)
    bindings = {}
    with inbox._open(home) as (queue, bound):
        if bound:
            bindings = {gid: (title, nick) for gid, title, nick in queue.execute(
                "SELECT gid,title,nickname FROM desktop_live UNION ALL SELECT gid,title,nickname FROM desktop_rooms")}
    count = 0
    for origin, end, group_count in db.execute("""
        SELECT m.group_id,max(m.id),count(*) FROM messages m JOIN groups g USING(group_id,account_id)
        WHERE m.account_id='main' AND g.kind='group'
          AND (substr(m.group_id,1,6)='local-' OR substr(m.message_id,1,8)<>'desktop:')
        GROUP BY m.group_id"""):
        start, prev_count = marks.get(origin, (0, None))
        if end <= start and prev_count is not None and group_count == prev_count:
            continue
        # 正式群只统计并追踪非 desktop:* 正式消息，避免主副号对账正常核销临时行导致 hist_count 变动而每分钟全历史重扫。
        scope_cond = "" if origin.startswith("local-") else "AND substr(message_id,1,8)<>'desktop:'"
        if start > 0:
            new_above_start = db.execute(
                f"SELECT count(*) FROM messages WHERE account_id='main' AND group_id=? {scope_cond} AND id>? AND id<=?",
                (origin, start, end),
            ).fetchone()[0]
            hist_count = db.execute(
                f"SELECT count(*) FROM messages WHERE account_id='main' AND group_id=? {scope_cond} AND id<=?",
                (origin, start),
            ).fetchone()[0]
            count_at_end = hist_count + new_above_start
            if prev_count is None or hist_count != prev_count:
                scan_from = 0
            else:
                scan_from = start
        else:
            count_at_end = db.execute(
                f"SELECT count(*) FROM messages WHERE account_id='main' AND group_id=? {scope_cond} AND id<=?",
                (origin, end),
            ).fetchone()[0]
            scan_from = 0
        gid, nick = origin, None
        if origin.startswith("local-"):
            if origin not in bindings:
                continue
            title, nick = bindings[origin]
            gid = relay.resolve_reply_group(db, origin, title, nick, home=home)
            if gid == origin:
                continue
        directory, events = None, []
        rows = db.execute(f"""
            SELECT id,sender_id,sender_name,timestamp,content FROM messages
            WHERE account_id='main' AND group_id=? {scope_cond} AND id>? AND id<=? AND type IN (0,25)
            AND length(content)<=500 AND content ~ ? ORDER BY id""",
            (origin, scan_from, end, _TERMS.pattern))
        for mid, sid, author, stamp, text in rows:
            if sid == "UNKNOWN" and (not nick or author == nick):
                continue
            directory = directory or speaker.Directory(home, db, gid)
            events.extend(event(directory, author, text, stamp, mid, sid=None if sid == "UNKNOWN" else sid))
        if events:
            # staged_ids 必须按消息实际所在的 origin 分组查邻句，避免 local- 映射到主群后查不到邻句。
            staged = profile_samples.staged_ids(db, origin, {x[-1] for x in events})
            events = [x for x in events if x[-1] not in staged]
        with profiles._transaction(home, 0) as state:
            _ensure_cursor_table(state)
            _insert(state, gid, origin, events)
            state.execute(
                "INSERT OR REPLACE INTO assertion_cursor(origin,last_id,seen_count) VALUES(?,?,?)",
                (origin, max(start, end), count_at_end),
            )
        count += len(events)
    return count


def rebuild(home, apply=False):
    """先做差异表，校验全部版本后一次事务写回。保留原证据和人工锁定状态。"""
    from .speaker import Directory
    path = profiles._path(home)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as conn:
        groups = [x[0] for x in conn.execute("SELECT DISTINCT group_id FROM profiles")]
    stats, changes, events, marks = Counter(), [], {}, {}
    for gid in groups:
        with sharing.group_archive(home, gid) as db:
            if db is None:
                raise PermissionError("群档案缺失")
            directory = Directory(home, db, gid)
            stored = profiles._stored(home, gid)
            index = profiles._index(directory.roster, stored)
            for sid, row in stored.items():
                if sid not in directory.roster:
                    raise PermissionError("待核实名册")
                fixed = profiles._fixed(row)
                before = profiles._fields(json.loads(row["fields"]))
                fields, evidence = profiles._document(db, gid, sid, row, index)
                # 身份与人工录入顺序原样保留。只重算生成的描述字段。
                for k in ("name", "gender", "nicknames", *fixed):
                    fields[k] = before[k]
                changes.append((gid, sid, row, fields, evidence, fixed, before))
                stats["members"] += 1
                stats["manual_fields"] += len(fixed)
                stats["updated"] += fields != before
                for k in ("background", "interests", "personality", "style"):
                    stats["changed_" + k] += fields[k] != before[k]
            marks[gid] = db.execute(
                "SELECT coalesce(max(id),0), count(*) FROM messages WHERE account_id='main' AND group_id=?",
                (gid,),
            ).fetchone()
            clause = "AND content ~ ?" if isinstance(db, profiles.Archive) else ""
            args = (gid, _TERMS.pattern) if clause else (gid,)
            events[gid] = []
            for mid, sid, stamp, text in db.execute(f"""
                SELECT id,sender_id,timestamp,content FROM messages WHERE group_id=? AND account_id='main'
                AND type IN (0,25) AND sender_id<>'UNKNOWN' AND length(content)<=500 {clause}
                ORDER BY timestamp,id""", args):
                if sid in directory.roster and topics(text):
                    events[gid].extend(event(directory, "", text, stamp, mid, sid=sid))
            staged = profile_samples.staged_ids(db, gid, {x[-1] for x in events[gid]})
            events[gid] = [x for x in events[gid] if x[-1] not in staged]
            stats.update(x[6] for x in events[gid])
    if not apply:
        return dict(stats)
    backup = path.with_name("group-profiles.before-"+time.strftime("%Y%m%d-%H%M%S")+".sqlite3")
    os.close(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    with closing(sqlite3.connect(path)) as src, closing(sqlite3.connect(backup)) as dst:
        src.backup(dst)
    with profiles._transaction(home, 0) as conn:
        conn.execute(_SCHEMA)
        for gid, sid, row, fields, evidence, fixed, before in changes:
            version = row["version"]
            latest = conn.execute("SELECT version FROM profiles WHERE group_id=? AND sender_id=?", (gid,sid)).fetchone()
            if not latest or latest[0] != version:
                raise profiles.VersionConflict("画像已变动，重新预览")
            if fields != before:
                version += 1
                conn.execute("UPDATE profiles SET fields=?,version=?,updated_at=? WHERE group_id=? AND sender_id=?",
                             (json.dumps(fields, ensure_ascii=False), version, int(time.time()), gid, sid))
            snapshot(conn, gid, sid, version, row["updated_at"], fields, evidence, fixed, prior=before)
        _ensure_cursor_table(conn)
        for gid, rows in events.items():
            last_id, seen_count = marks[gid]
            conn.execute(
                "INSERT OR REPLACE INTO assertion_cursor(origin,last_id,seen_count) VALUES(?,?,?)",
                (gid, last_id, seen_count),
            )
            _insert(conn, gid, gid, rows)
    return dict(stats, backup=backup.name)


if __name__ == "__main__":
    from .postgres import HOME
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    print(json.dumps(rebuild(HOME, parser.parse_args().apply)))
