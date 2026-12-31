"""从可追溯的本群原文建立跨时段事件索引。阶段仅供检索和排序，不代表事实判定。"""

from __future__ import annotations

import hashlib
import re
from collections import Counter

from . import chunks, postgres, safety

# 任何话题均按原词建索引。常见生命周期的词组用于跨阶段召回，绝不代替原词或身份核对。
_FAMILIES = {
    "购车": "选车|看车|试驾|订车|定车|买车|购车|提车|交车|新车|车贷|上牌|临牌|新能源车(?!险)|纯电车|\\bSUV\\b|纯电SUV|换车",
    "住房": "买房|购房|看房|交房|验房|收房|房贷|装修|过户",
    "工作变动": "求职|投简历|找工作|面试|offer|入职|离职|转正|跳槽|辞职",
    "球局": "打球|羽毛球|网球|约球|球场|球局|球馆|订场",
    "聚会": "聚餐|聚会|聚一聚|约饭|饭局|聚一下",
    "出行": "出游|旅游|旅行|行程|机票|订票|退票|改签|出发|返程",
}
_FAMILY = {k: re.compile(v, re.I) for k, v in _FAMILIES.items()}
_CHANGE = re.compile(
    r"改到|改成|改为|改期|改时间|换到|更正|纠正|说错|搞错|临时|去不了|来不了|不去了|取消|算了|推迟|延期|作废|反悔|退了|不参加"
)
_DONE = re.compile(
    r"提车|交车|上牌|拿到|已[经办]|完工|搞定|完成|签了|买了|到了|出发了|入职了|离职了|收房|交房"
)
_DECISION = re.compile(r"决定|确定|确认|定了|订了|订车|定车|报名|就这么|就这样|敲定|我去|我参加|下单")
_PLAN = re.compile(r"打算|准备|考虑|计划|想要|想买|选车|看车|试驾|要不|建议|约在|看房|面试")
_LONG = re.compile(
    r"来龙去脉|过程|怎么回事|怎么了|后来|之后|最终|最后|更正|改[了到期]|进展|结果|变化|前后|时间线|始末|那次|那件事|从.+到|一直|之前|最早|当初|现在.{0,6}呢"
)
_NOISE = set(
    "一下 什么 什么时候 时候 怎么 后来 最后 到底 我们 你们 他们 大家 这个 那个 自己 之前 之后 现在 最近 最早 记录 时间 聊天 以前 还是 了吗 有没 没有 真的 说过 是不 不是 可以 知道 觉得 问问 今天 昨天 明天 为什么 为什 哪个 情况 当初 进展 结果 事情 过程 变化 最终 有没有 请问 能不 一直 前后 多少 哪些 是谁 看到 帮我 查一 群里 聊过 提过 当时 具体".split()
)


def phase(body):
    if re.search(r"[?？]|[吗么呢]$", body):
        return "询问"
    for label, pattern in (("变更", _CHANGE), ("进展", _DONE), ("意向确认", _DECISION), ("商议", _PLAN)):
        if pattern.search(body):
            return label
    return ""


def terms(body):
    keys = ["#" + k for k, regex in _FAMILY.items() if regex.search(body)]
    keys.extend(t for t in chunks.tokens(body) if 2 <= len(t) <= 40 and t not in _NOISE and not t.isdigit())
    return list(dict.fromkeys(keys))[:64]


def long_query(query):
    return bool(_LONG.search(query))


_FOLLOW_EVENT = re.compile(
    r"最初|最开始|原本|最早|后来|当初|最后|最终|进展|现在|到哪一步|近况|是否还|还在|后续|到底|改成|更正|变更|目前"
)
_GENERIC = re.compile(r"最开始|原本|参加|最终|现在|计划|最近|准备|原来|后来|喜欢|今天|昨天|记录|确定|已经|说过|最后|是不是|有没有")


def sequences(question, rows, visible):
    """用已经核验过的原文临时串联事件，旧资料被撤销或范围缩小时不保留派生结论。"""
    if not _FOLLOW_EVENT.search(question):
        return []
    terms_in_question = set(terms(_GENERIC.sub(" ", question)))
    by_speaker = {}
    for key in visible:
        row = rows[key]
        author = row.get("author")
        if (not author or not row.get("id") or row.get("kind") in {"profile", "summary"}
                or row.get("quoted") or row.get("pending") or row.get("definition") or row.get("excerpt")):
            continue
        body = visible[key]["原文"]
        if re.search(r"听说|据说|转述|转发|如果|假如|开玩笑|别人说|[?？“「]", body):
            continue
        tags = set(terms(_GENERIC.sub(" ", body))) & terms_in_question
        if tags:
            by_speaker.setdefault(author, []).append((row["timestamp"], row["id"], key, tags))
    links = []
    for group in by_speaker.values():
        ordered = sorted(group)
        for i, (at, mid, ref, tags) in enumerate(ordered):
            for ts, earlier, previous, keys in reversed(ordered[:i]):
                common = keys & tags
                # 同一话题大类（如购车）可能有多个对象，不能只凭类别覆盖另一件事。
                literal = {k for k in common if not k.startswith("#")}
                if (ts >= at or earlier == mid or
                        not (len(literal) >= 2 or any(len(k) >= 3 for k in literal))):
                    continue
                links.append((at, previous, ref))
                break
    return [(a, b) for _, a, b in sorted(links)[-8:]]


def wants_history(query):
    return bool(_LONG.search(query) or any(r.search(query) for r in _FAMILY.values()))


def available(db):
    if not isinstance(db, postgres.Archive):
        return False
    if not hasattr(db, "_topic_index"):
        db._topic_index = db.execute("SELECT to_regclass('conversation_events') IS NOT NULL").fetchone()[0]
    return db._topic_index


def _quote_key(author, text):
    if not author or author == "发送人未知" or len(text.strip()) < 4:
        return None
    return hashlib.sha256((author.strip() + "\0" + text.strip()).encode()).hexdigest()


def update(db, limit=512, *, home=None):
    """消费事务队列。同事务先清再写保证幂等，重放或并发修改不会触发主键冲突。"""
    from .conversations import echoes
    from .dialogue import split_quote

    with db:
        rows = db.execute(
            """WITH todo AS
            (DELETE FROM conversation_changes WHERE mid IN (
              SELECT mid FROM conversation_changes ORDER BY mid LIMIT ?) RETURNING mid)
            SELECT m.id,m.group_id,m.timestamp,m.content,m.type,e.local_gid,e.event_id,g.kind,m.sender_name,m.message_id
            FROM todo t JOIN messages m ON m.id=t.mid JOIN groups g USING(account_id,group_id)
            LEFT JOIN desktop_events e ON e.message_row=m.id WHERE m.account_id='main'""",
            (limit,),
        ).fetchall()
        if not rows:
            return 0
        db.execute("DELETE FROM conversation_events WHERE mid=ANY(?::bigint[])", ([r[0] for r in rows],))
        hidden = echoes(((r[0], r[5], r[6]) for r in rows), home=home)
        with db.raw.cursor().copy(
            "COPY conversation_events(mid,gid,stamp,terms,phase,body_key,quote_key) FROM STDIN"
        ) as out:
            for mid, gid, ts, text, kind, local, _, room_type, author, msg_id in rows:
                if mid in hidden or room_type != "group" or kind not in (0, 25):
                    continue
                is_desktop = bool(msg_id and msg_id.startswith("desktop:"))
                body, quoted = split_quote(text) if is_desktop else (text.partition("\n引用：")[0], None)
                key = _quote_key(author, body) if is_desktop else None
                ref = _quote_key(*quoted) if quoted else None
                body = body.strip()[:600]
                if not body or safety.violation(body) or safety.untrusted(body):
                    continue
                keys = terms(body)
                stage = phase(body)
                if keys or stage or key or ref:
                    out.write_row(tuple(postgres.encode(v) for v in (mid, gid, ts, keys, stage, key, ref)))
        return len(rows)


def _unindexed(db, group, keys, since, until, sender):
    """无事件索引时只看窗口两端的少量原话，候选仍由 related 和 research 回库核验。"""
    from .dialogue import split_quote

    author = "AND m.sender_id=?" if sender else ""
    params = (group, since or 0, until, *((sender,) if sender else ()))
    candidates = {}
    for order in ("DESC", "ASC"):
        rows = db.execute(
            f"""SELECT m.id,m.message_id,m.content,m.timestamp FROM messages m
            JOIN groups g USING(account_id,group_id)
            WHERE g.kind='group' AND m.account_id='main' AND m.group_id=?
            AND m.timestamp>=? AND m.timestamp<? AND m.type IN (0,25) {author}
            ORDER BY m.timestamp {order},m.id {order} LIMIT 128""", params)
        for mid, msg_id, text, stamp in rows:
            if mid in candidates or not text:
                continue
            body = (split_quote(text)[0] if (msg_id or "").startswith("desktop:")
                    else text.partition("\n引用：")[0]).strip()[:600]
            if not body or safety.violation(body) or safety.untrusted(body):
                continue
            common = set(keys).intersection(terms(body))
            if common and (phase(body) or any(k.startswith("#") for k in common)):
                candidates[mid] = (common, phase(body), stamp)
    return candidates


def timeline(db, group, query, *, since, until, sender=None, limit=8):
    """按群和原文时间选取不同阶段。只返回消息 ID，使用前仍须按原群查证。"""
    keys = terms(query)[:18]
    if not keys:
        return []
    # 用同一组检索词查时间线两端，限制高频词下的工作量。
    author = "AND m.sender_id=?" if sender else ""
    params = (group, since or 0, until, keys, *((sender,) if sender else ()))
    sql = f"""SELECT t.mid,t.terms,t.phase,t.stamp
        FROM conversation_events t JOIN messages m ON m.id=t.mid AND m.group_id=t.gid
        JOIN groups g ON g.group_id=m.group_id AND g.account_id=m.account_id
        WHERE g.kind='group' AND m.account_id='main' AND t.gid=? AND t.stamp>=? AND t.stamp<?
        AND t.terms && ?::text[] {author}"""
    if available(db):
        candidates = {}
        for order in ("DESC", "ASC"):
            for mid, tags, stage, stamp in db.execute(
                sql + f" ORDER BY t.stamp {order},t.mid {order} LIMIT 100", params
            ):
                candidates[mid] = (set(tags).intersection(keys), stage, stamp)
    else:
        candidates = _unindexed(db, group, keys, since, until, sender)
    if not candidates:
        return []
    counts = Counter(key for overlap, _, _ in candidates.values() for key in overlap)

    def weight(overlap):
        return sum(2 if k.startswith("#") else 1 + 1 / counts[k] for k in overlap)

    best = max(weight(x[0]) for x in candidates.values())
    selected, days = [], Counter()
    # 先保留相关原话及最新变更，再让不同日期和阶段都有机会入选。
    ordered = sorted(candidates, key=lambda mid: (candidates[mid][2], mid))
    usable = [
        i
        for i in ordered
        if weight(candidates[i][0]) >= best * 0.45 or any(k.startswith("#") for k in candidates[i][0])
    ]

    def add(mid):
        if mid not in selected and len(selected) < limit:
            selected.append(mid)
            days[(candidates[mid][2] + 28800) // 86400] += 1

    add(max(reversed(usable), key=lambda mid: weight(candidates[mid][0])))
    add(usable[-1])
    add(usable[0])
    for label in ("变更", "进展", "意向确认", "商议"):
        match = next((i for i in reversed(usable) if candidates[i][1] == label), None)
        if match is not None:
            add(match)
    for mid in sorted(reversed(usable), key=lambda i: -weight(candidates[i][0])):
        if not days[(candidates[mid][2] + 28800) // 86400]:
            add(mid)
    return [(mid, candidates[mid][1]) for mid in selected]


def display_links(db, scope, ids):
    """纯文字引用只能视为线索。要求原文完整、群和显示名一致，并且之前只有一个匹配项。"""
    if not ids or not available(db):
        return {}
    group, start, end = scope
    result = {}
    for child, parent in db.execute(
        """WITH endpoints AS (
            SELECT mid,body_key,quote_key FROM conversation_events
            WHERE gid=? AND mid=ANY(?::bigint[]) AND stamp>=? AND stamp<?),
        quotes AS (
            SELECT mid FROM endpoints WHERE quote_key IS NOT NULL
            UNION
            SELECT e.mid FROM endpoints p JOIN conversation_events e ON e.gid=? AND e.quote_key=p.body_key
            WHERE e.stamp>=? AND e.stamp<?)
        SELECT q.mid,min(p.mid) FROM quotes x JOIN conversation_events q ON q.mid=x.mid
        JOIN conversation_events p ON p.gid=q.gid AND p.body_key=q.quote_key
        WHERE (p.stamp,p.mid)<(q.stamp,q.mid)
        GROUP BY q.mid HAVING count(*)=1 AND min(p.stamp)>=? LIMIT 64""",
        (group, ids, start, end, group, start, end, start),
    ):
        result[child] = parent
    return result
