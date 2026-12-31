"""执行一次请求范围内的只读工具，并重导出首轮预加载入口。"""
from __future__ import annotations

import json
import time

from .. import autonomous, reasoning as r, websearch
from . import evidence, policy
from .preload import (
    _ANCHOR_LOCK,
    _RECENT_ANCHORS,
    _clean_recent,
    _enrich_stickers,
    _fetch_media,
    _format_profile_row,
    _pick_tail,
    _safe_preload_text,
    format_media,
    preload_avatars,
    preload_knowledge,
    preload_media,
    preload_member_directory,
    preload_profiles,
    preload_recall,
    preload_recent,
    prepare_social,
    recent,
)
from .protocol import ARCHIVE


def query(s, a, visible):
    op = a["action"]
    c, t, api = s.scope, s.turn, s.services
    cmd = dict(a)
    if op == "context":
        ref = cmd.pop("ref", None)
        if ref not in visible or not s.rows[ref].get("id"):
            raise ValueError("未找到消息编号")
        cmd["id"] = s.rows[ref]["id"]
    if "person" in cmd:
        member = policy.resolve_member(s, cmd["person"])
        if member is None:
            raise ValueError("未找到成员")
        cmd["person"] = member.person
    elif op in ("statements", "profile", "style") and len(s.focus) == 1:
        cmd["person"] = s.focus[0].person
    if op == "profile":
        pid = cmd.get("person")
        if pid is None:
            raise ValueError("需要指定成员")
        if api.profile_version:
            s.versions[pid] = api.profile_version(pid)
    if op in ("style", "statements"):
        s.style = op == "style" or s.style
        cmd.update(action="read", mode="sample" if op == "style" else "latest", limit=40)
    if op == "read":
        if "cursor" in cmd:
            cursor = cmd.pop("cursor")
            if cursor not in s.cursors or len(cmd) != 1:
                raise ValueError("无效游标")
            cmd = s.cursors[cursor]
        cmd.setdefault("limit", 40)
        cmd.setdefault("mode", "latest")
    allowed = {s.rows[k]["id"] for k in visible if s.rows[k].get("id")}
    rows, meta = api.step(
        command=cmd,
        question=c.previous if c.resume else t.question,
        now=t.now,
        window=c.window,
        visible=allowed,
        targets=s.focus,
        hint=c.previous,
        dated={x["id"] for x in s.rows.values() if x.get("dated")},
    )
    if op == "profile" and any(row.get("person", cmd["person"]) != cmd["person"] for row in rows):
        raise r.InvalidSource("profile_scope_mismatch")
    if "start" in cmd or "end" in cmd or cmd.get("mode") in ("oldest", "sample"):
        rows = [dict(row, dated=True) for row in rows]
    if op == "read" and meta.get("mode") != "sample":
        offset = cmd.get("offset", 0) + cmd["limit"]
        if offset < meta.get("total", 0):
            key = f"page{len(s.cursors) + 1}"
            s.cursors[key] = dict(cmd, offset=offset)
            s.data[key] = "有下一页"
    if op == "period":
        if not rows:
            rows = recent(s)
            s.trace("coverage", recent_only=True)
        s.data["覆盖范围"], _ = r._coverage(c.window, t.now, rows)
        s.trace("period_sample", **meta)
    return rows


def set_web(s, result):
    if result:
        s.web = result
        for i, row in enumerate(result[0]):
            s.data[f"w{i}"] = row
    elif s.media:
        s.media["公开背景未核实"] = True
    else:
        s.data["未核实"] = "公开查询没有可用结果"


def format_web(result):
    if not result or not result[0]:
        return "（公网搜索没有返回相关结果，请直接说明没查到或基于常识回答）"
    sources, meta = result
    lines = []
    for i, row in enumerate(sources, 1):
        date_s = f" · {row['发布日期']}" if row.get("发布日期") else ""
        lines.append(f"[{i}] {row['标题']} ({row['来源']}{date_s})\n    {row['摘要']}")
    if meta.get("degraded"):
        lines.append("（注：当前为备用搜索引擎结果）")
    return "\n".join(lines)


def execute(s, a, visible):
    t, c, api = s.turn, s.scope, s.services
    op = a["action"]
    policy.authorize(s, a, visible)
    if op in ARCHIVE:
        with autonomous.budget(max(3.0, s.budget.archive_end - time.monotonic())):
            if op == "stats":
                targets = s.focus
                if "person" in a:
                    member = policy.resolve_member(s, a["person"])
                    if member is None:
                        raise ValueError("未找到成员")
                    targets = [member]
                s.stats = api.stats(c.directory, targets, t.now, c.window)
                s.data["stats"] = s.stats or "没有可用统计"
                s.trace("stats", count=len((s.stats or {}).get("成员", [])))
                s.check()
                return json.dumps(s.stats or "没有可用统计", ensure_ascii=False)
            if op == "search_events":
                if not api.search_events:
                    return "（本群暂无历史事件记录）"
                as_of = a.get("as_of")
                try:
                    ev_rows = api.search_events(a.get("query", ""), as_of=as_of) if as_of else api.search_events(a.get("query", ""))
                except TypeError:
                    ev_rows = api.search_events(a.get("query", ""))
                s.check()
                if not ev_rows:
                    return "（未找到匹配的历史事件记录）"
                status_cn = {"active": "有效", "superseded": "已更正", "cancelled": "已取消"}
                lines = []
                for ev in ev_rows:
                    st = status_cn.get(ev.get("status"), ev.get("status") or "")
                    dt_tag = f" 涉及日期:{ev['event_date']}" if ev.get("event_date") else ""
                    until_tag = f" -> 失效:{ev['valid_until']}" if ev.get("valid_until") else ""
                    line = (
                        f"- [{st}] {ev['topic']}：{ev['summary']}{dt_tag}（记录:{ev['valid_from']}{until_tag}）"
                    )
                    lineage = ev.get("lineage") or []
                    if lineage:
                        prev_parts = " -> ".join(f"{p['summary']}({p['valid_from']})" for p in lineage[-2:])
                        line += f" ｜ 变更前：{prev_parts}"
                    lines.append(line)
                return "\n".join(lines)
            rows = recent(s) if op == "recent" else query(s, a, visible)
            s.check()
            added = evidence.record(s, rows, op, s.rows[a["ref"]] if op == "context" else None)
            new_visible = evidence.project(s)
            if op == "profile":
                parts = [_format_profile_row(s.rows[ref]) for ref in added if ref in s.rows]
                return "\n".join(p for p in parts if p) or "（该成员暂无本群画像）"
            out = evidence.format_rows(s, added, new_visible)
            if op == "read" and s.cursors:
                latest_page = f"page{len(s.cursors)}"
                if latest_page in s.data:
                    out += f"\n（还有更早记录，如需继续翻页可调 read(cursor=\"{latest_page}\")）"
            if "覆盖范围" in s.data:
                out = f"覆盖范围：{json.dumps(s.data['覆盖范围'], ensure_ascii=False)}\n" + out
            return out
    if op in {"date", "calculate"}:
        res = getattr(evidence, op)(s, a, visible)
        s.data[f"c{s.budget.tools}"] = res
        s.check()
        return json.dumps(res, ensure_ascii=False)
    if op == "media":
        out = _fetch_media(s)
        s.check()
        return out
    if op in {"web_search", "public_lookup"}:
        def observe(event, **data):
            if event == "web":
                s.lookup_status = data.get("status", "")
            s.trace(event, **data)

        q = a["query"].strip()
        news = bool(a.get("news", False)) or websearch.release_query(q)
        result = websearch.search_direct(
            q, news=news, search_fn=api.web_search, trace=observe, now=t.now, directory=c.directory
        )
        set_web(s, result)
        s.check()
        if not result and s.lookup_status in ("timeout", "unavailable", "budget"):
            return "（这次没能完成搜索，实时情况未核实。简短说明即可，不要猜测。）"
        return format_web(result)
    raise ValueError("不支持的工具")
