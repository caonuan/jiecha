"""群内自主检索。模型只选择固定工具和业务参数，群、数据库、SQL 和调用预算由宿主绑定。"""
from __future__ import annotations

import json
import re
from collections import Counter
from itertools import zip_longest
from datetime import date, datetime, timedelta, timezone

from .profiles import note_context
from . import safety, topics
from .reasoning import InvalidSource, unsafe
from .search import prefer_recent, search_room as search

_ZONE = timezone(timedelta(hours=8))
_MAX_CHARS = 24000


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _day(value, *, end=False):
    if not value:
        return None
    if not isinstance(value, str):
        raise ValueError
    if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d",value):
        dt = datetime.strptime(value,"%Y-%m-%d %H:%M").replace(tzinfo=_ZONE)
        return int(dt.timestamp()) + (60 if end else 0)
    d = date.fromisoformat(value) + timedelta(days=int(end))
    return int(datetime(d.year, d.month, d.day, tzinfo=_ZONE).timestamp())


def _int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError
    return value


def _date(ts):
    return "未知" if ts is None else datetime.fromtimestamp(ts, _ZONE).strftime("%Y-%m-%d %H:%M")


def _sample(rows, size):
    if len(rows) <= size:
        return rows
    return [rows[i * (len(rows) - 1) // (size - 1)] for i in range(size)]


def _message(row):
    from .dialogue import split_quote
    name = row["sender_name"]
    if not name or name == row["sender_id"]:
        name = "群成员"
    text = row["content"]
    if row["message_id"].startswith("desktop:"):
        text = split_quote(text)[0]
    elif row["type"] == 25:
        text = text.partition("\n引用：")[0]
    return dict(id=row["id"], timestamp=row["timestamp"], position=row["position"], sender_name=name[:64],
                quoted=row["type"] == 25 or text != row["content"],
                msg_type=row["type"],
                media_generated=row["type"] in (1, 3) or text.startswith(("[图片·机器识别]", "[视频·机器识别]")),
                content=text[:600], context="", evidence_ids=[row["id"]])


def _safe(row):
    return bool(row["content"].strip()) and not any(
        (unsafe(row[key]) or safety.untrusted(row[key])) for key in ("content", "sender_name", "context"))


# 只有以下固定查询片段能访问正文；模型输入一律作为绑定参数。
_MESSAGES = """FROM messages m JOIN groups g USING(account_id,group_id)
    WHERE m.account_id='main' AND m.group_id=? AND g.kind='group'"""
_ORDER = "m.timestamp,m.position,m.id"


def format_profile_row(group, pid, profile):
    """把单名成员画像包装成统一只读证据行，供 profile 工具与会话批量预加载共享。"""
    if not profile:
        return None
    if (profile.get("person_id", pid) != pid or profile.get("group_id", group) != group
            or profile.get("account_id", "main") != "main" or profile.get("kind", "group") != "group"):
        raise InvalidSource("profile_scope_mismatch")
    fields = {k: profile[k] for k in ("name", "aliases", "messages") if k in profile}
    note = note_context(profile.get("note"))
    allowed = ("name", "nicknames", "gender", "personality", "background", "interests", "style")
    fields["本群成员画像，推测仅供参考"] = {k: v for k, v in profile.get("fields", {}).items()
                                          if k in allowed and isinstance(v, str) and v}
    if profile.get("claims") and len(_json(profile["claims"])) <= 2400:
        fields["背景逐句依据"] = profile["claims"]
    content = _json({**note, **fields})
    return dict(kind="profile", id=None, person=pid, timestamp=profile.get("updated_at"),
                sender_name=str(profile.get("name", "群成员"))[:64],
                content=content, context="", evidence_ids=[])


class _Room:
    def __init__(self, conn, group, embed, profile_lookup, since, until, secondary=None, *,
                 now, recent, non_evidence):
        self.since, self.until = since, until
        self.now, self.recent, self.non_evidence = now, recent, non_evidence
        self.dated = set()
        self.conn, self.group, self.embed, self.profile_lookup = conn, group, embed, profile_lookup
        if (not isinstance(group, str) or not group.strip() or "\0" in group or
                not conn.execute("SELECT 1 FROM groups WHERE account_id='main' AND group_id=? "
                                 "AND kind='group'", (group,)).fetchone()):
            raise PermissionError("非法群")
        self.groups = (group, secondary) if secondary else (group,)
        marks = ",".join("?" for _ in self.groups)
        self.messages = _MESSAGES.replace("m.group_id=?", f"m.group_id IN ({marks})")
        self.secondary = secondary
        self.members = {}
        self.labels = {}
        for person, sid, nick, name, old in conn.execute("""
            SELECT p.person_id,m.sender_id,m.group_nickname,m.account_name,a.name
            FROM members m JOIN groups g USING(account_id,group_id)
            JOIN people p USING(account_id,sender_id)
            LEFT JOIN aliases a USING(account_id,group_id,sender_id)
            WHERE m.account_id='main' AND m.group_id=? AND g.kind='group'
        """, (group,)):
            self.members[person] = sid
            labels = self.labels.setdefault(person, [])
            for label in (nick, name, old):
                if label and label != sid and label not in labels and not unsafe(label) and not safety.violation(label) and not safety.untrusted(label):
                    labels.append(label[:64])
        self.visible = set()
        self.history_query = False
        self.short_hint = ""

    def _search(self, query, opts, sid, meta):
        limit = _int(opts.get("limit", 12), 1, 40)
        if not query:
            raise ValueError
        meta.update(limit=limit, mode="hybrid" if self.embed else "keyword")
        args = dict(account_id="main", group_id=self.group, secondary=self.secondary,
                    limit=min(100, limit * 2) if self.non_evidence else limit, sender_id=sid,
                    now=self.now, recent=self.recent, dialogue=True, non_evidence=self.non_evidence,
                    history=self.history_query,
                    since=meta["since"], until=meta["until"])
        try:
            hits = search(self.conn, query, embed=self.embed, **args)
        except (PermissionError, InvalidSource):
            raise
        except (OSError, RuntimeError, ValueError):
            if not self.embed:
                raise
            meta["mode"] = "keyword_fallback"
            hits = search(self.conn, query, embed=None, **args)
        from .related import _SHORT
        if self.short_hint and _SHORT.fullmatch(query) and meta.get("mode") != "keyword_fallback":
            # 原词候选保留。只用同一轮的已核实问题补齐无独立语义的短答。
            expanded = (self.short_hint[:100] + " " + query)[:170]
            more = search(self.conn, expanded, embed=self.embed, **args)
            meta["expanded"] = expanded
            merged = {}
            for pair in zip_longest(more,hits):
                for h in pair:
                    if h:
                        merged.setdefault(h["id"], h)
            hits = list(merged.values())
        return self._verified_hits(hits, sid, meta, limit)

    def _verified_hits(self, hits, sid, meta, limit):
        blocked = self.non_evidence({i for h in hits for i in h["evidence_ids"]}) if self.non_evidence else set()
        rows = []
        for hit in hits:
            ids = hit["evidence_ids"]
            if (hit.get("account_id") != "main" or hit.get("group_id") not in self.groups
                    or hit.get("kind", "group") != "group" or not 1 <= len(ids) <= 16
                    or type(hit.get("id")) is not int or hit["id"] not in ids
                    or any(type(i) is not int or i <= 0 for i in ids)):
                raise InvalidSource("history_scope_mismatch")
            marks = ",".join("?" for _ in ids)
            found = {r["id"]: r for r in self.conn.execute(
                f"SELECT m.* {_MESSAGES} AND m.id IN ({marks})", (hit["group_id"], *ids))}
            if (len(found) != len(set(ids)) or (sid is not None and found[hit["id"]]["sender_id"] != sid)
                    or any((meta["since"] is not None and r["timestamp"] < meta["since"]) or
                           (meta["until"] is not None and r["timestamp"] >= meta["until"])
                           or r["timestamp"] > self.now
                           for r in found.values())):
                raise InvalidSource("history_context_mismatch")
            # 仅使用本群逐条核实后的上下文，忽略索引中可能过期的正文。
            if hit["id"] in blocked:
                continue
            row = _message(found[hit["id"]])
            others = [_message(found[i]) for i in ids if i != hit["id"] and i not in blocked]
            others = [r for r in others if _safe(r)]
            # 只统计实际进入上下文的消息，邻接发言带上时间，便于辨认先后更正。
            lines = []
            links = hit.get("links", {})
            # 关联标签只取自同群原文中的引用关系，不信任模型推测。
            verified = {i:j for i,j in links.items() if i in found and j in found
                        and i not in blocked and j not in blocked and found[i]["reply_to"]==found[j]["message_id"]}
            remaining = 1000
            for other in others:
                prefix = f'{_date(other["timestamp"])} {other["sender_name"]}：'
                if remaining <= len(prefix):
                    break
                if verified.get(row["id"]) == other["id"]:
                    prefix = "【本条引用的原话】"+prefix
                elif verified.get(other["id"]) == row["id"]:
                    prefix = "【直接回复本条】"+prefix
                elif other["id"] in hit.get("display_matches", []):
                    prefix = "【引用文字匹配，未核实身份】"+prefix
                elif other["id"] in verified:
                    prefix = "【回复"+found[verified[other["id"]]]["sender_name"][:32]+"】"+prefix
                elif topics.phase(other["content"])=="变更" and other["timestamp"]>=row["timestamp"]:
                    prefix = "【后续变更线索，需核对话题】"+prefix
                line = (prefix + other["content"])[:remaining]
                lines.append(line)
                row["evidence_ids"].append(other["id"])
                if getattr(self, "separate", False):
                    row.setdefault("neighbors", []).append(other)
                remaining -= len(line) + 1
            if lines:
                row["line_sizes"] = [len(line) for line in lines]
            if row["id"] in verified:
                other = found[verified[row["id"]]]
                if other["id"] in row["evidence_ids"]:
                    row["reply_label"] = f'{_date(other["timestamp"])} {other["sender_name"][:32]}'
            if hit.get("stage"):
                row["stage"] = hit["stage"]
            row.update(context="\n".join(lines), score=hit["score"], similarity=hit["similarity"],
                       recency_weight=hit.get("recency_weight", 1.0))
            if _safe(row):
                rows.append(row)
                if len(rows) == limit:
                    break
        return rows

    def _context(self, opts, meta):
        mid = _int(opts.get("id"), 1, 2**63-1)
        if mid not in self.visible:
            raise PermissionError("只能展开已检索到的消息")
        center = self.conn.execute(f"SELECT m.* {self.messages} AND m.id=?", (*self.groups, mid)).fetchone()
        if not center:
            raise InvalidSource("missing_context")
        meta["id"] = mid
        stamp = center["timestamp"], center["position"], center["id"]
        where, params = self.messages, list(self.groups)
        for clause, val in (("m.timestamp>=?", meta["since"]), ("m.timestamp<?", meta["until"])):
            if val is not None:
                where += " AND " + clause
                params.append(val)
        if ((meta["since"] is not None and stamp[0] < meta["since"])
                or (meta["until"] is not None and stamp[0] >= meta["until"])):
            raise InvalidSource("context_outside_window")
        def side(key, op, direction):
            meta[key] = _int(opts.get(key, 10), 0, 40)
            # 未指定旧事时，避免一条陈年命中展开几十条无关闲聊。
            if self.recent and mid not in self.dated and self.now - stamp[0] > 90 * 86400:
                meta[key] = min(meta[key], 3)
            order = ",".join(c + direction for c in _ORDER.split(","))
            return [_message(r) for r in self.conn.execute(
                f"SELECT m.* {where} AND ({_ORDER}) {op} (?,?,?) ORDER BY {order} LIMIT ?",
                (*params, *stamp, meta[key]))]
        return side("before", "<", " DESC")[::-1] + [_message(center)] + side("after", ">", " ASC")

    def _read(self, query, opts, sid, meta, *, fold=False):
        mode = opts.get("mode", "latest" if self.recent else "sample")
        if mode not in ("sample", "latest", "oldest"):
            raise ValueError
        limit = _int(opts.get("limit", 100), 1, 150)
        offset = _int(opts.get("offset", 0), 0, 1_000_000)
        where = self.messages + " AND m.content<>''"
        args = list(self.groups)
        contains = "instr(lower(m.content),lower(?))>0" if fold else "instr(m.content,?)>0"
        for clause, val in (("m.sender_id=?", sid), ("m.timestamp>=?", meta["since"]),
                            ("m.timestamp<?", meta["until"]), (contains, query or None)):
            if val is not None:
                where += " AND " + clause
                args.append(val)
        total = self.conn.execute("SELECT count(*) " + where, args).fetchone()[0]
        meta.update(total=total, mode=mode, offset=offset, limit=limit)
        if mode == "sample" and total > limit:
            if offset:
                raise ValueError
            # 先按时间只排列行号，最后按同一群取正文。保留首尾两个时段。
            indices = [i * (total - 1) // max(1, limit - 1) + 1 for i in range(limit)]
            marks = ",".join("?" for _ in indices)
            sql = f"""WITH numbered AS (
                SELECT m.id,row_number() OVER(ORDER BY {_ORDER}) num {where}
                ) SELECT m.* {self.messages} AND m.id IN
                (SELECT id FROM numbered WHERE num IN ({marks})) ORDER BY {_ORDER}"""
            params = (*args, *self.groups, *indices)
        else:
            order = _ORDER if mode != "latest" else "m.timestamp DESC,m.position DESC,m.id DESC"
            sql = f"SELECT m.* {where} ORDER BY {order} LIMIT ? OFFSET ?"
            params = (*args, limit, offset)
        raw = self.conn.execute(sql,params).fetchall()
        if query and limit<=36 and raw:
            from . import related
            by_id = {}
            for group in self.groups:
                seeds = [related._raw_hit(r,1) for r in raw if r["group_id"]==group]
                hits = related.enrich(self.conn,seeds,query,group,sender=sid,since=meta["since"],
                                      until=meta["until"],now=self.now,non_evidence=self.non_evidence,
                                      expand_only=True,limit=limit)
                by_id.update((r["id"],r) for r in self._verified_hits(hits,sid,meta,limit))
            return [by_id[r["id"]] for r in raw if r["id"] in by_id]
        return [_message(r) for r in raw]

    def period_sample(self):
        """跨日概览由宿主固定范围。先按北京时间分日，再按小时分配当天的样本。"""
        end = min(self.until, int(self.now) + 1)
        where = self.messages + " AND m.timestamp>=? AND m.timestamp<? AND m.content<>''"
        args = (*self.groups, self.since, end)
        # 只排行号，单个小时刷屏时最多保留 16 个位置（含首尾），正文最后按群回查。
        slots = self.conn.execute(f"""
            WITH numbered AS (
              SELECT m.id,m.timestamp,
                     row_number() OVER (PARTITION BY m.timestamp/3600 ORDER BY {_ORDER}) AS n,
                     count(*) OVER (PARTITION BY m.timestamp/3600) AS amount
              {where}
            )
            SELECT id,timestamp,amount,n FROM numbered
            WHERE amount<=16 OR n=1 OR n=amount OR ((n-1)*15)/nullif(amount-1,0) > ((n-2)*15)/nullif(amount-1,0)
            ORDER BY timestamp,n""", args)
        days, totals = {}, {}
        for mid, stamp, amount, n in slots:
            day = _date(stamp)[:10]
            days.setdefault(day, {}).setdefault(stamp // 3600, []).append((mid, stamp))
            if n == 1:
                totals[day] = totals.get(day, 0) + amount
        limit = 120
        quota = min(48, limit // max(1, len(days)))
        ids, coverage = [], []
        for day, hours in days.items():
            buckets = list(hours.values())
            coverage.append(dict(日期=day, 首条=_date(buckets[0][0][1]), 末条=_date(buckets[-1][-1][1]),
                                 有正文条数=totals[day]))
            # 多取一些位置，留出剔除助手旧答、本轮请求及不安全消息的余量。
            for bucket in buckets:
                ids.extend(mid for mid, _ in _sample(bucket, max(2, 3 * quota // len(buckets))))
        by_day = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            blocked = self.non_evidence(chunk) if self.non_evidence else set()
            marks = ",".join("?" for _ in chunk)
            for raw in self.conn.execute(f"SELECT m.* {where} AND m.id IN ({marks}) ORDER BY {_ORDER}",
                                         (*args, *chunk)):
                if raw["id"] in blocked:
                    continue
                row = _message(raw)
                if raw["type"] == 25:
                    row["content"] = row["content"].partition("\n引用：")[0]
                if _safe(row):
                    row["content"] = row["content"][:160]
                    by_day.setdefault(_date(row["timestamp"])[:10], []).append(row)
        # 各天轮流进入最终字符预算，保证大段长文不会挤掉后面的日期。
        batches = []
        for item in coverage:
            picked = _sample(by_day.get(item["日期"], []), quota)
            if picked:
                if len(picked) > 2:
                    picked.insert(1, picked.pop())
                batches.append(picked)
        rows = _combine(batches)
        counts = Counter(_date(row["timestamp"])[:10] for row in rows)
        for item in coverage:
            item["入选条数"] = counts[item["日期"]]
        return rows, dict(mode="sample", since=self.since, until=end, limit=limit,
                          total=sum(totals.values()), daily=coverage)

    def _profile(self, pid):
        # 画像归纳可能引用窗口以外的发言，有时间范围时只能读原文。
        if pid is None or self.profile_lookup is None or self.since is not None or self.until is not None:
            return []
        row = format_profile_row(self.group, pid, self.profile_lookup(pid))
        return [row] if row else []

    def tool(self, plan, *, fold=False):
        action = plan.get("action")
        allowed = {"search": {"query", "person", "start", "end", "limit"},
                   "read": {"query", "person", "start", "end", "limit", "mode", "offset"},
                   "profile": {"person"}, "context": {"id", "before", "after"}}
        if action not in allowed or not plan.keys() <= allowed[action] | {"action"}:
            raise ValueError
        query = plan.get("query") or ""
        if not isinstance(query, str) or len(query) > 180 or unsafe(query):
            raise ValueError
        pid = plan.get("person")
        if pid is not None and (type(pid) is not int or pid not in self.members):
            raise ValueError
        sid = self.members.get(pid)
        start, end = _day(plan.get("start")), _day(plan.get("end"), end=True)
        if self.since is not None:
            start = max(self.since, start) if start is not None else self.since
        if self.until is not None:
            end = min(self.until, end) if end is not None else self.until
        if start is not None and end is not None and start >= end:
            raise ValueError
        meta = dict(query=query.strip(), person=pid, since=start, until=end)
        if action in {"read", "context"}:
            meta["until"] = min(end, int(self.now)+1) if end is not None else int(self.now)+1
        if action == "context":
            rows = self._context(plan, meta)
        elif action == "profile":
            rows = self._profile(pid)
        elif action == "read":
            rows = self._read(query.strip(), plan, sid, meta, fold=fold)
        else:
            rows = self._search(query.strip(), plan, sid, meta)
        if action in {"read", "context"} and self.non_evidence:
            blocked = self.non_evidence({r["id"] for r in rows})
            rows = [r for r in rows if r["id"] not in blocked]
        rows = [r for r in rows if _safe(r)]
        for r in rows:
            if pid and action in ("read", "search"):
                r["person"] = pid
            self.visible.update(r["evidence_ids"])
            if start is not None or end is not None or plan.get("mode") in {"sample", "oldest"}:
                self.dated.update(r["evidence_ids"])
        return rows, meta


def _combine(batches):
    """轮流取各次工作的证据，让后续更正和不同时间段都有机会进入最终上下文。"""
    if any("neighbors" in row for batch in batches for row in batch):
        from .harness.evidence import related
        merged=[]
        for batch in batches:
            flat=[]
            for original in batch:
                row=dict(original)
                neighbors=row.pop("neighbors",())
                flat.append(row)
                flat.extend(other for other in neighbors if related(row,other,"")
                            and (not row.get("person") or row["person"]==other.get("author")))
            merged.append(flat)
        batches=merged
    result, seen, size = [], set(), 0
    for rank in range(max(map(len, batches), default=0)):
        for batch in reversed(batches):
            if rank >= len(batch):
                continue
            row = batch[rank]
            key = row["id"] if row["id"] is not None else row["content"]
            cost = len(_json(row))
            if key in seen or size + cost > _MAX_CHARS:
                continue
            result.append(row)
            seen.add(key)
            size += cost
    # 优先保留单列的原话，再按前后文原文编号去重。行内可有换行，使用已核实的长度拆分。
    shown = {r["id"] for r in result if r["id"] is not None}
    for index, r in enumerate(result):
        if not r.get("line_sizes"):
            continue
        row = result[index] = dict(r)
        lines, ids, offset = [], [row["id"]], 0
        for mid, size in zip(row["evidence_ids"][1:], row.pop("line_sizes")):
            if mid not in shown:
                ids.append(mid)
                lines.append(row["context"][offset:offset+size])
                shown.add(mid)
            offset += size + 1
        row.update(context="\n".join(lines), evidence_ids=ids)
    by_id={r["id"]:r for r in result if r.get("id")}
    for i,row in enumerate(result):
        parent=by_id.get(row.get("reply_id"))
        if parent:
            result[i]=dict(row,reply_label=f'{_date(parent["timestamp"])} {parent["sender_name"][:32]}')
    return sorted(result, key=lambda r: (r["timestamp"] or 0, r.get("position", 0), r["id"] or 0))


def _interaction_rows(room, targets, trace):
    """按双方已核实的发言人编号查各自提及对方的正文。引用、邻居、第三方转述均不作佐证。"""
    from . import appellations, facts
    if (len(targets)!=2 or targets[0].person==targets[1].person or
            any(t.group!=room.group or t.person not in room.members or t.ambiguous for t in targets)):
        raise InvalidSource("interaction_scope_mismatch")
    # 按本群完整名册做最长匹配，不能在另一个人的长昵称中截出单字外号。
    labels = {str(pid):list(names) for pid,names in room.labels.items()}
    for t in targets:
        labels[str(t.person)].extend([t.display,t.name,t.preferred])
    index = appellations.Index(labels)
    result = []
    for author, other in (targets, targets[::-1]):
        found = {}
        for name in dict.fromkeys((other.display, other.name, other.preferred)):
            if not name or len(name)>64 or unsafe(name) or safety.untrusted(name):
                continue
            # 只读发言本身。小于等于 36 条的关键词查询会自动带上邻居上下文。
            rows,_ = room.tool(dict(action="read", mode="latest", person=author.person, query=name, limit=40))
            for row in rows:
                body = row["content"]
                if (name not in body or row["media_generated"] or len(body)>200 or
                        safety.PII.search(body) or facts.FAMILY.search(body) or safety.violation(body,request=True)):
                    continue
                # 摘录没有上文，无法把“他说某某”“听说某某”归给被点名的当事人。
                if re.search(r"(?:听说|据说|有人说|[他她]们?[^，。！？\n]{0,8}(?:说|提到|叫|喊))",body):
                    continue
                if not any(owner==str(other.person) and body[start:end]==name
                           and (not start or body[start-1]!="@" or end==len(body) or body[end].isspace())
                           for start,end,_,owner in index.spans(body)):
                    continue
                if not body.replace(name,"").strip(" @，。！？!?,"):
                    continue
                found[row["id"]] = row
        picked = sorted(found.values(), key=lambda r:(r["timestamp"],r["id"]), reverse=True)[:6]
        trace("search", dict(group_id=room.group, strategy="interaction",person=author.person,
                             count=len(picked),rows=picked))
        result.extend(picked)
    return sorted(result, key=lambda r:(r["timestamp"],r["id"]))


def step(conn, *, group_id, question, now, command, visible, embed=None, secondary=None,
         profile_lookup=None, since=None, until=None, non_evidence=None, targets=(), hint="", dated=()):
    """每次重新绑定数据库与群。只接收宿主解析过的一个工具请求。"""
    if unsafe(question):
        raise PermissionError("请求越界")
    room = _Room(conn, group_id, embed, profile_lookup, since, until, secondary,
                 now=now, recent=since is None and until is None and prefer_recent(question),
                 non_evidence=non_evidence)
    if any(t.group != group_id or t.person not in room.members for t in targets):
        raise InvalidSource("subject_scope_mismatch")
    room.history_query = topics.long_query(question)
    room.visible.update(visible)
    room.dated.update(dated)
    if not unsafe(hint) and not safety.untrusted(hint):
        room.short_hint = hint
    if command["action"] == "interaction":
        return _interaction_rows(room, targets, lambda *_: None), {}
    if command["action"] == "period":
        if since is None or until is None or not 86400 < until-since <= 31*86400:
            raise ValueError("invalid_window")
        return room.period_sample()
    # 只在单步接口返回结构化原话。身份、引用关系从当前群重新读取，不信任向量命中或昵称。
    room.separate = True
    if command["action"] == "mentions":
        from . import appellations
        term = command.get("query")
        if (len(targets) != 1 or targets[0].ambiguous or set(command) != {"action", "query"}
                or not isinstance(term, str) or not 2 <= len(term) <= 32 or not term.isalnum()
                or targets[0].display not in question
                or not appellations.contains_label(question.replace(targets[0].display, " "), term)):
            raise InvalidSource("mention_scope_mismatch")
        rows, meta = room.tool(dict(action="read", mode="latest", person=targets[0].person,
                                    query=term, limit=40), fold=True)
    else:
        rows, meta = room.tool(command)
    flat = [item for row in rows for item in (row, *row.get("neighbors", ())) if item.get("id")]
    ids = sorted({item["id"] for item in flat})
    if ids:
        authors = {sid: person for person, sid in room.members.items()}
        marks = ",".join("?" for _ in ids)
        bound = {i: (authors.get(sid), gid, mid, reply) for i,gid,sid,mid,reply in conn.execute(
            f"SELECT m.id,m.group_id,m.sender_id,m.message_id,m.reply_to {room.messages} AND m.id IN ({marks})",
            (*room.groups, *ids))}
        if len(bound) != len(ids):
            raise InvalidSource("stale_message")
        messages = {(gid, key): i for i,(_,gid,key,_) in bound.items() if key}
        for row in flat:
            author, gid, _, reply = bound[row["id"]]
            row.update(author=author, reply_id=messages.get((gid, reply)), has_reply=bool(reply), context="", evidence_ids=[row["id"]])
            row.pop("line_sizes", None)
            row.pop("reply_label", None)
    return rows, meta
