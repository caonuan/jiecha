"""给已核准的单一来源群补查对话。每次取原文都受该群、账号和半开时间窗限制。"""

from __future__ import annotations

import re
from collections import defaultdict

from . import safety, topics

_BASE = """ FROM messages m JOIN groups g USING(account_id,group_id)
    WHERE m.account_id='main' AND m.group_id=? AND g.kind='group'
    AND m.timestamp>=? AND m.timestamp<? AND m.content<>'' """
_ORDER = "m.timestamp,m.position,m.id"
_SHORT = re.compile(
    r"^(?:行|行啊|是|是的|好|好的|可以|可以啊|那行|算了|去|不去|就那[里儿]|没问题|我也去|同意|不行)[啊哦吧呀！。，!?？ ]*$"
)


def _rows(db, scope, field, values):
    if values:
        marks = ",".join("?" for _ in values)
        return db.execute(
            "SELECT m.*" + _BASE + f" AND m.{field} IN ({marks}) ORDER BY {_ORDER}", (*scope, *values)
        ).fetchall()
    return []


def _near(db, scope, source):
    for op, order in (("<", " DESC"), (">", " ASC")):
        order_by = ",".join(c + order for c in _ORDER.split(","))
        yield from db.execute(
            "SELECT m.*"
            + _BASE
            + f""" AND ({_ORDER}) {op} (?,?,?)
                AND m.timestamp BETWEEN ? AND ? ORDER BY {order_by} LIMIT 4""",
            (
                *scope,
                source["timestamp"],
                source["position"],
                source["id"],
                source["timestamp"] - 300,
                source["timestamp"] + 300,
            ),
        )


def _body(row):
    from .dialogue import split_quote

    if row["message_id"].startswith("desktop:"):
        return split_quote(row["content"])[0]
    return row["content"].partition("\n引用：")[0]


def _rank(row, query, keys):
    text = _body(row)[:600]
    return (query.casefold() in text.casefold(), len(keys.intersection(topics.terms(text))))


def _raw_hit(row, score, stage=""):
    return dict(
        row, score=score, similarity=None, evidence_ids=[row["id"]], chunk_id=None, context="", stage=stage
    )


def _edge_hits(db, scope, query, keys, sender, lower, upper):
    # 旧向量只接受整个片段落窗。直接取窗口内首尾各 12 条，覆盖被时间边界截断的片段。
    results = []
    author_sql = " AND m.sender_id=?" if sender else ""
    params = (*scope, sender) if sender else scope
    for direction in (" ASC", " DESC"):
        if (direction == " ASC" and not lower) or (direction == " DESC" and not upper):
            continue
        order = ",".join(c + direction for c in _ORDER.split(","))
        for row in db.execute("SELECT m.*" + _BASE + author_sql + f" ORDER BY {order} LIMIT 12", params):
            exact, common = _rank(row, query, keys)
            if exact or common >= max(1, min(2, len(keys))):
                results.append(_raw_hit(row, 0.15 if exact else 0.045))
    return results


def _links(db, scope, seeds):
    """由原生消息 ID 双向展开，不在不同账号来源之间猜测引用目标。"""
    parent_keys = {r["reply_to"] for r in seeds if r["reply_to"]}
    parents = {r["message_id"]: r for r in _rows(db, scope, "message_id", sorted(parent_keys))}
    children = defaultdict(list)
    if seeds:
        keys = [r["message_id"] for r in seeds]
        marks = ",".join("?" for _ in keys)
        # 每个原问题最多保留近期的四个回复，避免热门接龙挤掉其他引用。
        rows = db.execute(
            """SELECT * FROM (SELECT m.*,row_number() OVER (
            PARTITION BY m.reply_to ORDER BY m.timestamp DESC,m.position DESC,m.id DESC) AS n"""
            + _BASE
            + f" AND m.reply_to IN ({marks})) sub WHERE n<=4 ORDER BY n",
            (*scope, *keys),
        )
        for r in rows:
            children[r["reply_to"]].append(r)
    display = topics.display_links(
        db, scope, [r["id"] for r in seeds if r["message_id"].startswith("desktop:")]
    )
    inferred = defaultdict(list)
    if display:
        from .dialogue import split_quote

        rows = {r["id"]: r for r in _rows(db, scope, "id", list(set(display) | set(display.values())))}
        for child, parent in display.items():
            if child not in rows or parent not in rows or rows[child]["reply_to"]:
                continue
            author, text = split_quote(rows[child]["content"])[1] or ("", "")
            if author == rows[parent]["sender_name"] and text == _body(rows[parent]).strip():
                inferred[child].append(rows[parent])
                inferred[parent].append(rows[child])
    return parents, children, inferred


def _same(a, b):
    # 未认领的副号显示名只作邻接线索，不能据此跨时段合并人物。
    sid = a["sender_id"]
    return sid and sid != "UNKNOWN" and sid == b["sender_id"]


def _safe(r):
    from .reasoning import unsafe

    return all(not unsafe(v) and not safety.untrusted(v) for v in (_body(r)[:600], r["sender_name"]))


def enrich(
    db,
    hits,
    query,
    group,
    *,
    sender=None,
    since=None,
    until=None,
    now=None,
    history=False,
    non_evidence=None,
    limit=12,
    expand_only=False,
):
    end = until if until is not None else 2**63 - 1
    if now is not None:
        end = min(int(now) + 1, end)
    scope = (group, since or 0, end)
    keys = set(topics.terms(query))
    extras = (
        []
        if expand_only
        else _edge_hits(
            db, scope, query, keys, sender, since is not None, until is not None or now is not None
        )
    )
    stages = {}
    if not expand_only and (history or topics.wants_history(query)):
        stages = dict(topics.timeline(db, group, query, since=since, until=end, sender=sender))
        for row in _rows(db, scope, "id", list(stages)):
            extras.append(_raw_hit(row, 0.11, stages[row["id"]]))
    candidates = list(hits) + extras
    all_ids = {i for h in candidates for i in h["evidence_ids"]}
    if not all_ids:
        return []
    # 先按群、账号与时间窗严格验证所有候选 ID 归属（含空正文消息），越界仍抛 PermissionError；再过滤空正文。
    id_list = sorted(all_ids)
    marks = ",".join("?" for _ in id_list)
    scoped_ids = {
        r[0]
        for r in db.execute(
            f"""SELECT m.id FROM messages m JOIN groups g USING(account_id,group_id)
                WHERE m.account_id='main' AND m.group_id=? AND g.kind='group'
                  AND m.timestamp>=? AND m.timestamp<? AND m.id IN ({marks})""",
            (*scope, *id_list),
        )
    }
    if scoped_ids != all_ids:
        raise PermissionError("候选原文不属于本群或当前时段")
    known = {r["id"]: r for r in _rows(db, scope, "id", id_list)}
    if not known:
        return []
    excluded = non_evidence(all_ids) if non_evidence else set()
    chosen = {}
    for h in candidates:
        # 即使代表消息是本轮提问或助手旧答，也保留段内其他可核对的原文。
        ids = [i for i in dict.fromkeys(h["evidence_ids"]) if i in known and i not in excluded]
        possible = [
            known[i]
            for i in ids
            if i in h.get("member_ids", ids) and (not sender or known[i]["sender_id"] == sender)
        ]
        if not possible:
            continue
        source = max(possible, key=lambda r: (_rank(r, query, keys), r["id"] == h["id"]))
        mid = source["id"]
        if not _safe(source):
            continue
        exact, common = _rank(source, query, keys)
        score = h["score"] + min(0.03, common * 0.006)
        if mid in chosen:
            prev = chosen[mid]
            ids = list(dict.fromkeys(prev["evidence_ids"] + ids))
            score = max(score, prev["score"])
            h = prev
        chosen[mid] = dict(h, **dict(source), score=score, evidence_ids=ids, stage=stages.get(mid, ""))
    ranked = sorted(chosen.values(), key=lambda h: -h["score"])
    if not ranked:
        return []
    if not expand_only:
        # 有清晰主题时舍弃很弱的纯向量命中。没有原词命中时仍保留同义词检索。
        direct = {
            h["id"]
            for h in ranked
            if h["id"] in stages or any(any(_rank(known[i], query, keys)) for i in h["evidence_ids"])
        }
        if direct:
            best = max(h.get("similarity") or 0 for h in ranked)
            ranked = [
                h for h in ranked if h["id"] in direct or (h.get("similarity") or 0) >= max(0.55, best - 0.1)
            ]
    top = ranked[: min(limit, 8)]
    top_ids = {h["id"] for h in top}
    # 段内其他人的引用也要一起处理，不能只盯着代表消息。
    seed_ids = list(dict.fromkeys(i for h in top for i in h["evidence_ids"]))
    parents, children, inferred = _links(db, scope, [known[i] for i in seed_ids])
    for h in ranked:
        root = known[h["id"]]
        explicit, links, matches = [], {}, []
        if h["id"] in top_ids:
            for i in dict.fromkeys([h["id"], *h["evidence_ids"]]):
                r = known[i]
                if i != h["id"] and not _rank(r, query, keys)[1] and not _SHORT.fullmatch(_body(r)):
                    continue
                for match in inferred[i]:
                    explicit.append(match)
                    matches.append(match["id"])
                p = parents.get(r["reply_to"])
                if p is not None:
                    explicit.append(p)
                    links[r["id"]] = p["id"]
                for child in children[r["message_id"]]:
                    explicit.append(child)
                    links[child["id"]] = i
        related = []
        if h["id"] in top_ids:
            # 后续变更可以接在问题的直接答复之后。没有明确引用时，相邻仅作弱线索。
            anchors = [root] + [
                r for r in explicit if r["reply_to"] == root["message_id"] or r["id"] in matches
            ][:2]
            for a in anchors:
                for r in _near(db, scope, a):
                    body = _body(r)[:600]
                    common = keys.intersection(topics.terms(body))
                    if (
                        common
                        or ("@" + a["sender_name"] in body and a["sender_name"])
                        or (_same(a, r) and topics.phase(body) == "变更" and r["timestamp"] >= a["timestamp"])
                        or (
                            _SHORT.fullmatch(_body(a))
                            and not a["reply_to"]
                            and topics.phase(body) == "询问"
                            and r["timestamp"] <= a["timestamp"]
                        )
                    ):
                        related.append(r)
        segment = [known[i] for i in h["evidence_ids"]]
        if explicit:
            # 有直接引用时，不把夹在问答中间的其他话题也当作对话的一部分。
            segment = [
                r
                for r in segment
                if r["id"] in links
                or r["id"] in links.values()
                or keys.intersection(topics.terms(_body(r)))
                or _same(r, root)
                and topics.phase(_body(r)) == "变更"
            ]
        ordered = [*explicit, *related, *segment]
        pool = {root["id"]: root}
        for r in ordered:
            if len(pool) >= 16:
                break
            if r["id"] not in excluded and r["id"] not in pool and _safe(r):
                pool[r["id"]] = r
        # 非代表消息也可能是助手的旧回复，必须按同群回执再过滤一次。
        h["display_matches"] = matches
        h["links"] = links
        h["pool"] = pool
    blocked = non_evidence({i for h in ranked for i in h["pool"]}) if non_evidence else set()
    for h in ranked:
        pool = h.pop("pool")
        ids = [i for i in pool if i not in blocked]
        h["evidence_ids"] = ids
        if since is not None or until is not None or now is not None:
            # 命中消息的导出正文也可能内嵌窗口外引文。
            h["content"] = _body(h)
        h.pop("member_ids", None)
        h["links"] = {i: j for i, j in h["links"].items() if i in ids and j in ids}
        h["display_matches"] = [i for i in h["display_matches"] if i in ids]
        if h["links"] or h["display_matches"]:
            h["score"] += 0.025
        if any(topics.phase(_body(pool[i])) == "变更" for i in ids):
            h["score"] += 0.01
        h["context"] = "\n".join(
            f"{pool[i]['sender_name']}：{_body(pool[i])[:350]}"
            for i in sorted(ids, key=lambda i: pool[i]["timestamp"])
        )[:1400]
    ranked = [h for h in ranked if h["id"] not in blocked]
    ranked.sort(key=lambda h: -h["score"])
    if stages and (history or topics.long_query(query)):
        # 相关度之外保留首尾节点和阶段变化，避免同一次讨论占满候选。
        by_id = {h["id"]: h for h in ranked}
        priority = [by_id[i] for i in stages if i in by_id]
        first = ranked[:1]
        picked = list(dict.fromkeys(h["id"] for h in [*first, *priority, *ranked]))
        ranked = [by_id[i] for i in picked]
    return ranked[:limit]
