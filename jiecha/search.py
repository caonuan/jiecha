"""全文索引与本地嵌入的混合检索。SQL 在召回、原文和引用三个环节限制来源及会话。"""
from __future__ import annotations

import array
import heapq
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing

from . import postgres, qdrant, settings
from .chunks import tokens

_MODEL = getattr(settings, "EMBED_MODEL", "qwen3-embedding-0.6b")
_HISTORICAL = re.compile(
    r"当年|那年|那时|当初|最早|最初|第一次|以前|从前|曾经|过去|旧事|旧账|往事|历史|历年|历来|"
    r"长期|这几年|这些年|多年来|以来|至今|各阶段|演变|变迁|变化|趋势|去年|前年|"
    r"\d+年(?:前|以来)|[一二两三四五六七八九十几]+年前|(?:19|20)\d{2}(?:年|[./-]|\b)")


def prefer_recent(question):
    return not _HISTORICAL.search(question)


def recency_weight(now, stamp):
    """两天和三十天两个半衰期。保留原相关度，今日最多加权 85%。"""
    days = max(0, now - stamp) / 86400
    return 1 + 0.50 * 2 ** (-days / 2) + 0.35 * 2 ** (-days / 30)


def _vectors(embed, texts, dim):
    rows = list(embed(texts))
    if len(rows) != len(texts):
        raise ValueError("嵌入结果数量与输入不一致")
    blobs = []
    for row in rows:
        values = [float(x) for x in row]
        length = math.hypot(*values)
        if not length or not math.isfinite(length) or (dim is not None and dim != len(values)):
            raise ValueError("向量长度、数值或维数异常")
        dim = len(values)
        vec = array.array("f", (x / length for x in values))
        if sys.byteorder != "little":
            vec.byteswap()
        blobs.append(vec.tobytes())
    return blobs


def index_embeddings(conn: sqlite3.Connection, embed, *, account_id="main", batch_size=16,
                     limit=None, model=_MODEL, progress=None) -> dict:
    """按模型幂等、分批提交，可从失败批次恢复。progress 只接收两个计数。"""
    if not account_id or not model or not 1 <= batch_size <= 512 or (limit is not None and limit < 0):
        raise ValueError("请核对账号、模型、批次大小和上限")
    missing = [r[0] for r in conn.execute("""
        WITH ordered AS (
            SELECT c.id, c.group_id, row_number() OVER (
                PARTITION BY c.group_id ORDER BY m.timestamp DESC,c.id DESC
            ) AS depth
            FROM chunks c JOIN messages m ON m.id=c.last_id WHERE c.account_id=?
        )
        SELECT id FROM ordered
        WHERE NOT EXISTS(SELECT 1 FROM embeddings e WHERE e.chunk_id=ordered.id AND e.model=?)
        ORDER BY depth,group_id
    """, (account_id, model))]
    pending = missing[:limit]
    current = conn.execute("SELECT length(vector) FROM embeddings WHERE model=? LIMIT 1",
                           (model,)).fetchone()
    dim = current[0] // 4 if current else None
    indexed = 0
    for i in range(0, len(pending), batch_size):
        ids = pending[i:i + batch_size]
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(f"""
            SELECT id,content FROM chunks WHERE account_id=? AND id IN ({marks}) ORDER BY id
        """, (account_id, *ids)).fetchall()
        if not rows:
            continue
        blobs = _vectors(embed, [r["content"] for r in rows], dim)
        dim = len(blobs[0]) // 4
        with conn:
            # 请求过程中若片段失效，不得把旧向量关联给新文本。
            indexed += conn.executemany("""
                INSERT INTO embeddings(chunk_id,model,vector)
                SELECT id,?,? FROM chunks WHERE id=? AND account_id=? ON CONFLICT DO NOTHING
            """, ((model, blob, row["id"], account_id)
                  for row, blob in zip(rows, blobs))).rowcount
        if progress:
            progress(indexed, len(pending))
    remaining = conn.execute("""
        SELECT count(*) FROM chunks c WHERE account_id=?
        AND NOT EXISTS(SELECT 1 FROM embeddings e WHERE e.chunk_id=c.id AND e.model=?)
    """, (account_id, model)).fetchone()[0]
    return dict(indexed=indexed, total=len(pending), remaining=remaining)


def _similarities(cursor, query):
    """分块计算归一化向量点积，避免一次加载整个向量库。"""
    try:
        import numpy as np
    except ImportError:
        np = None

    while rows := cursor.fetchmany(1024):
        if any(len(blob) != len(query) for _, blob, _ in rows):
            raise ValueError("向量库维数不一致，请为新模型使用独立版本号")
        if np is not None:
            q = np.frombuffer(query, dtype="<f4")
            matrix = np.frombuffer(b"".join(blob for _, blob, _ in rows), dtype="<f4")
            scores = np.einsum("ij,j->i", matrix.reshape(len(rows), -1), q)
            for (key, _, stamp), score in zip(rows, scores):
                yield float(score), key, stamp
        else:
            q = array.array("f", query)
            if sys.byteorder != "little":
                q.byteswap()
            for key, blob, stamp in rows:
                vector = array.array("f", blob)
                if sys.byteorder != "little":
                    vector.byteswap()
                yield sum(a * b for a, b in zip(q, vector)), key, stamp


def _scope(account_id, group_id, sender_id, since, until, *, pg=False):
    # None 仅用于本人的跨会话查询。空白群 ID 永远不能退化成全库查询。
    if not account_id or (group_id is not None and not group_id.strip()):
        raise ValueError("查询范围无效")
    predicates = ["c.account_id=?"]
    args = [account_id]
    if group_id is not None:
        predicates.extend(["c.group_id=?", "g.kind='group'"])
        args.append(group_id)
    if sender_id is not None:
        members = ("json_array_elements_text(c.message_ids::json) j JOIN messages m ON m.id=j.value::bigint"
                   if pg else "json_each(c.message_ids) j CROSS JOIN messages m ON m.id=j.value")
        predicates.append(f"""EXISTS (
            SELECT 1 FROM {members}
            WHERE m.account_id=c.account_id AND m.group_id=c.group_id AND m.sender_id=?)""")
        args.append(sender_id)
    if since is not None:
        predicates.append("(SELECT timestamp FROM messages WHERE id=c.first_id)>=?")
        args.append(since)
    if until is not None:
        predicates.append("(SELECT timestamp FROM messages WHERE id=c.last_id)<?")
        args.append(until)
    return " AND ".join(predicates), args


_TS_SAFE = re.compile(r"^[0-9a-zA-Z\u3400-\u9fff\U00020000-\U0002fa1f]+$")


def _lexical(conn, query, terms, scope, args, cap, *, recent=False):
    # 同分候选在截断前按真实时间破同分，补录旧消息可能拿到更大的行号。
    tie = "(SELECT timestamp FROM messages WHERE id=c.last_id) DESC," if recent else ""
    if terms and not (len(query) == 1 and not query.isascii()):
        if isinstance(conn, postgres.Archive):
            # 严格过滤可能破坏 to_tsquery 语法的特殊 Unicode 符号（如 ❶），保留 | 并集语义；全被过滤时退回子串检索。
            pg_terms = [t for t in terms if _TS_SAFE.fullmatch(t)]
            if pg_terms:
                match = " | ".join(pg_terms)
                rows = conn.execute(f"""
                    SELECT c.id FROM chunk_fts f JOIN chunks c ON c.id=f.rowid
                    JOIN groups g USING(account_id,group_id)
                    WHERE {scope} AND to_tsvector('simple',f.tokens) @@ to_tsquery('simple',?)
                    ORDER BY ts_rank(to_tsvector('simple',f.tokens),to_tsquery('simple',?)) DESC,
                             {tie} c.id DESC LIMIT ?
                """, (*args, match, match, cap))
                return [r[0] for r in rows]
            rows = conn.execute(f"""
                SELECT c.id FROM chunks c JOIN groups g USING(account_id,group_id)
                WHERE {scope} AND instr(c.content,?)>0 ORDER BY {tie} c.id DESC LIMIT ?
            """, (*args, query, cap))
            return [r[0] for r in rows]
        match = " OR ".join(f'"{t}"' for t in terms)
        rows = conn.execute(f"""
            SELECT c.id FROM chunk_fts
            JOIN chunks c ON c.id=chunk_fts.rowid
            JOIN groups g USING(account_id,group_id)
            WHERE {scope} AND chunk_fts MATCH ? ORDER BY rank, {tie} c.id DESC LIMIT ?
        """, (*args, match, cap))
    else:
        # 单个汉字和表情无法通过双字索引召回。
        rows = conn.execute(f"""
            SELECT c.id FROM chunks c JOIN groups g USING(account_id,group_id)
            WHERE {scope} AND instr(c.content,?)>0 ORDER BY {tie} c.id DESC LIMIT ?
        """, (*args, query, cap))
    return [r[0] for r in rows]


def _semantic(conn, query, embed, model, scope, args, cap, *,
              account_id="main", group_id=None, sender_id=None, since=None, until=None, recent_since=None):
    state = qdrant.state(conn) if account_id == "main" and model == _MODEL else None
    vector = None
    scores = {}
    nearby = []

    def keep_recent(score, key, stamp):
        if recent_since is None or stamp < recent_since or score < 0.45:
            return
        pair = (min(1.0, score), key)
        if len(nearby) < 3:
            heapq.heappush(nearby, pair)
        else:
            heapq.heappushpop(nearby, pair)

    local = ""
    skip_local = False
    if state and state["enabled"] and state["ready"] and state["points"]:
        vector = _vectors(embed, [query], qdrant.DIM)[0]
        try:
            scores = qdrant.query(state, vector, group_id, sender_id, since, until, cap)
        except qdrant.Unavailable:
            # 复用同一查询向量，从主库精确召回。不要向其他服务发送请求。
            pass
        else:
            # 成员的多年发言可能占满全时段候选。复用同一向量，补取最近一个月的候选。
            if recent_since is not None and len(scores) == cap:
                try:
                    scores.update(qdrant.query(state, vector, group_id, sender_id, recent_since, until, 3))
                except qdrant.Unavailable:
                    pass  # 全时段结果仍可用
            # 后台新增向量在下次核对前仍可搜索。私聊只在本人入口本地合并。
            has_pending = bool(conn.execute("SELECT 1 FROM qdrant_pending LIMIT 1").fetchone())
            has_private = (group_id is None and bool(conn.execute(
                "SELECT 1 FROM groups WHERE account_id='main' AND kind='private' LIMIT 1"
            ).fetchone()))
            if not has_pending and not has_private:
                skip_local = True
            else:
                sources = []
                if has_pending:
                    sources.append("SELECT chunk_id FROM qdrant_pending")
                if has_private:
                    sources.append("""SELECT id FROM chunks JOIN groups USING(account_id,group_id)
                                       WHERE account_id='main' AND kind='private'""")
                local = " AND e.chunk_id IN (" + " UNION ".join(sources) + ")"
    # 先限定可访问片段，读取本地向量时按主键顺序扫描。
    join = "JOIN" if isinstance(conn, postgres.Archive) else "CROSS JOIN"
    start = "(SELECT timestamp FROM messages WHERE id=c.first_id)" if recent_since is not None else "NULL"
    sql = f"""
        SELECT c.id,e.vector,{start} FROM embeddings e
        {join} chunks c ON e.chunk_id=c.id
        JOIN groups g USING(account_id,group_id) WHERE {scope} AND e.model=?{local}
    """
    params = (*args, model)
    if vector is None:
        sample = conn.execute(sql + " LIMIT 1", params).fetchone()
        if not sample:
            return {}, {}
        vector = _vectors(embed, [query], len(sample["vector"]) // 4)[0]
    if scores:
        # 远端只提供候选 ID，按本地权限和时间范围复核后再参与排名。
        marks = ",".join("?" for _ in scores)
        valid = conn.execute(f"""
            SELECT c.id,{start} FROM chunks c JOIN groups g USING(account_id,group_id)
            WHERE {scope} AND g.kind='group' AND c.id IN ({marks})
        """, (*args, *scores))
        scoped = {}
        for key, stamp in valid:
            scoped[key] = scores[key]
            keep_recent(scores[key], key, stamp)
        scores = scoped

    def local_scores(rows):
        for score, key, stamp in _similarities(rows, vector):
            keep_recent(score, key, stamp)
            yield score, key

    if not skip_local:
        cursor = (conn.vector_cursor(sql, params) if isinstance(conn, postgres.Archive)
                  else closing(conn.execute(sql, params)))
        with cursor as rows:
            for score, key in heapq.nlargest(cap, local_scores(rows)):
                if score > 0:
                    scores[key] = min(1.0, score)
    best = dict(heapq.nlargest(cap, scores.items(), key=lambda item: (item[1], item[0])))
    threshold = max(0.45, max(best.values(), default=0) - 0.12)
    fresh = {key: score for score, key in sorted(nearby, reverse=True) if score >= threshold}
    return best, fresh


def _hit(conn, chunk, query, terms, sender_id, since, until, recent, *, prefetched=None):
    key = (chunk["account_id"], chunk["group_id"])
    ids = json.loads(chunk["message_ids"])
    if prefetched is not None and all((key, mid) in prefetched for mid in ids):
        rows = [prefetched[(key, mid)] for mid in ids]
        rows.sort(key=lambda r: (r["timestamp"], r["position"], r["id"]))
    else:
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(f"""
            SELECT id,sender_id,sender_name,timestamp,content,message_id,reply_to,type,position FROM messages
            WHERE account_id=? AND group_id=? AND id IN ({marks}) ORDER BY timestamp,position,id
        """, (*key, *ids))
    candidates = [row for row in rows if sender_id is None or row["sender_id"] == sender_id]
    if not candidates:
        return None

    def score(row):
        text = row["content"]
        return (query.casefold() in text.casefold(), len(terms.intersection(tokens(text))),
                row["timestamp"] if recent else 0)

    row = max(candidates, key=score)
    context = chunk["content"]
    evidence_ids = list(ids)
    if row["reply_to"]:
        ref = conn.execute("""
            SELECT id,timestamp,sender_name,content FROM messages
            WHERE account_id=? AND group_id=? AND message_id=? AND content<>''
        """, (*key, row["reply_to"])).fetchone()
        if (ref and ref["id"] not in ids and (since is None or ref["timestamp"] >= since)
                and (until is None or ref["timestamp"] < until)):
            evidence_ids.insert(0, ref["id"])
            context = f"引用 {ref['sender_name']}：{ref['content'][:300]}\n{context}"
    out = dict(row, account_id=key[0], group_id=key[1], group_name=chunk["group_name"],
               context=context, chunk_id=chunk["id"], member_ids=ids, evidence_ids=evidence_ids)
    out.pop("position", None)
    return out


def _recall(conn, query, *, account_id="main", group_id=None, limit=5, embed=None, model=_MODEL,
            sender_id=None, since=None, until=None, now=None, recent=None):
    query = query.strip()
    if not query or not 1 <= limit <= 100:
        raise ValueError("查询不能为空，条数须为 1 到 100")
    recent = since is None and until is None and (prefer_recent(query) if recent is None else recent)
    clock = (time.time() if now is None else now) if recent else None
    if now is not None:
        until = min(until, int(now)+1) if until is not None else int(now)+1
    scope, args = _scope(account_id, group_id, sender_id, since, until, pg=isinstance(conn, postgres.Archive))
    terms = list(dict.fromkeys(tokens(query)))[:64]
    cap = max(30, limit * 4)
    lexical = _lexical(conn, query, terms, scope, args, cap, recent=recent)
    semantic, fresh = {}, {}
    if embed:
        recent_since = int(clock) - 30*86400 if recent and group_id and sender_id else None
        semantic, fresh = _semantic(conn, query, embed, model, scope, args, cap,
                                    account_id=account_id, group_id=group_id, sender_id=sender_id,
                                    since=since, until=until, recent_since=recent_since)
    ranks = Counter()
    for rank, chunk_id in enumerate(lexical):
        ranks[chunk_id] += 1 / (20 + rank)
    for rank, (chunk_id, similarity) in enumerate(semantic.items()):
        # 副号档案还很小时，向量第一名也可能几乎不相关。只对纯语义弱命中降权。
        factor = min(1.0, similarity / 0.55) if recent and chunk_id not in ranks else 1.0
        ranks[chunk_id] += factor / (20 + rank)
    # 近期通道只设保底分，同一片段不会因为两次向量检索而重复计分。
    for rank, (chunk_id, similarity) in enumerate(fresh.items()):
        ranks[chunk_id] = max(ranks[chunk_id], min(1.0, similarity / 0.55) / (25 + rank))
    semantic.update(fresh)
    return query, scope, args, ranks, semantic, terms, since, until, clock


def search(conn: sqlite3.Connection, query: str, *, account_id="main", group_id=None,
           limit=5, embed=None, model=_MODEL, sender_id=None, since=None, until=None,
           now=None, recent=None) -> list[dict]:
    """按排名融合全文和向量。可选时间范围为 [since,until)，只返回完全在范围内的片段。

    sender_id 限定命中作者，片段与引用仍可包含同会话其他作者。授权由调用方绑定，
    群内请求不得使用 group_id=None。模型切换时需切换 model 版本号。
    """
    query, scope, args, ranks, semantic, terms, since, until, clock = _recall(
        conn, query, account_id=account_id, group_id=group_id, limit=limit, embed=embed,
        model=model, sender_id=sender_id, since=since, until=until, now=now, recent=recent,
    )
    if not ranks:
        return []
    # 外部模型调用已经结束。只在取片段及引用期间使用一致快照，
    # 避免并发导入使片段、原文及其引用来自不同批次。
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        return _evidence(conn, scope, args, ranks, semantic, query, terms, sender_id, since, until, limit, clock)
    finally:
        if own_snapshot:
            conn.rollback()


def _evidence(conn, scope, args, ranks, semantic, query, terms, sender_id, since, until, limit, clock):
    marks = ",".join("?" for _ in ranks)
    candidates = {}
    for chunk in conn.execute(f"""
        SELECT c.*,g.group_name,(SELECT timestamp FROM messages WHERE id=c.last_id) AS last_ts
        FROM chunks c JOIN groups g USING(account_id,group_id)
        WHERE {scope} AND c.id IN ({marks})
    """, (*args, *ranks)):
        cid = chunk["id"]
        candidates[cid] = chunk
        if query.casefold() in chunk["content"].casefold():
            ranks[cid] += 0.1
        if clock is not None:
            ranks[cid] *= recency_weight(clock, chunk["last_ts"])
    # 按 (account_id, group_id) 批量预取候选段内的原文，消除逐段 _hit 的 N+1 查询。
    ordered = [cid for cid, _ in ranks.most_common() if cid in candidates]
    by_group: dict[tuple[str, str], set[int]] = {}
    for cid in ordered[: max(limit * 3, 24)]:
        ch = candidates[cid]
        by_group.setdefault((ch["account_id"], ch["group_id"]), set()).update(json.loads(ch["message_ids"]))
    prefetched = {}
    for gkey, mids in by_group.items():
        if not mids:
            continue
        id_list = sorted(mids)
        for i in range(0, len(id_list), 500):
            batch = id_list[i:i + 500]
            qmarks = ",".join("?" for _ in batch)
            for mrow in conn.execute(f"""
                SELECT id,sender_id,sender_name,timestamp,content,message_id,reply_to,type,position
                FROM messages WHERE account_id=? AND group_id=? AND id IN ({qmarks})
            """, (*gkey, *batch)):
                prefetched[(gkey, mrow["id"])] = mrow
    term_set = set(terms)
    results, seen = [], set()
    for cid in ordered:
        rank = ranks[cid]
        ch = candidates[cid]
        hit = _hit(conn, ch, query, term_set, sender_id, since, until, clock is not None,
                   prefetched=prefetched)
        if hit and hit["id"] not in seen:
            seen.add(hit["id"])
            hit.update(score=rank, similarity=semantic.get(cid))
            if clock is not None:
                hit["recency_weight"] = recency_weight(clock, ch["last_ts"])
            results.append(hit)
            if len(results) == limit:
                break
    return results


def search_room(conn, query, *, group_id, secondary=None, limit, embed,
                dialogue=False, non_evidence=None, history=False, **kwargs):
    """主号和副号各自在原群范围内召回，保留原始群 ID 供逐条核验。"""
    if not group_id:
        raise PermissionError
    groups = (group_id, secondary) if secondary and secondary != group_id else (group_id,)
    cache = {}

    def cached(texts):
        key = tuple(texts)
        if key not in cache:
            cache[key] = embed(texts)
        return cache[key]

    hits = []
    for gid in groups:
        if dialogue:
            from .related import enrich
            if kwargs.get("account_id","main")!="main":
                raise PermissionError("对话检索仅限已绑定的群归档")
            # 先在事务外完成外部 embed/Qdrant 召回，再在单个 REPEATABLE READ 快照内连续执行 _evidence 与 enrich。
            q_text, scope, args, ranks, semantic, terms, since, until, clock = _recall(
                conn, query, group_id=gid, limit=limit, embed=cached if embed else None, **kwargs)
            own_snapshot = not conn.in_transaction
            if own_snapshot:
                conn.execute("BEGIN")
            try:
                rows = (_evidence(conn, scope, args, ranks, semantic, q_text, terms,
                                  kwargs.get("sender_id"), since, until, limit, clock)
                        if ranks else [])
                if any(row["group_id"] != gid for row in rows):
                    raise PermissionError("检索越界")
                rows = enrich(conn,rows,query,gid,sender=kwargs.get("sender_id"),since=kwargs.get("since"),
                              until=kwargs.get("until"),now=kwargs.get("now"),limit=limit,
                              non_evidence=non_evidence,history=history)
            finally:
                if own_snapshot:
                    conn.rollback()
        else:
            rows = search(conn, query, group_id=gid, limit=limit,
                          embed=cached if embed else None, **kwargs)
            if any(row["group_id"] != gid for row in rows):
                raise PermissionError("检索越界")
        hits.extend(rows)
    if len(groups) == 1:
        return hits
    hits.sort(key=lambda row: (row["score"], row["timestamp"]), reverse=True)
    return hits[:limit]
