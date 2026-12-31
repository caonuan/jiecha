"""管理端微信工作台。按群试聊、查看调用和管理人物画像，不提供微信收发。"""
from __future__ import annotations

import json
import os
import re
import sys
from contextlib import closing

from . import autonomous, inbox, models, relay, sharing, tracking
from .scope import scoped_agent
from .storage import exists, readonly
from .voice import ASSISTANT_NAME, friend

from .settings import HOME
ACTIONS = {
    "original": {"id"},
    "records": {"source", "kind", "query", "since", "until", "cursor"},
    "state": set(), "chat": {"thread", "question"}, "history": {"thread"},
    "traces": {"kind", "page"}, "detail": {"id"}, "members": set(), "profile": {"person"},
    "generate": {"person"}, "save": {"person", "fields", "version", "evidence"},
    "reset": {"person", "version"}, "search": {"query"}, "context": {"id"},
}


class Offline:
    simulated = False
    verifies_mentions = False
    account_id = "secondary"

    def send(self, *args):
        raise PermissionError

    def poll(self, *args):
        raise PermissionError


def _text(value, size):
    if not isinstance(value, str) or not value.strip() or len(value) > size or "\0" in value:
        raise ValueError
    return value.strip()


def _num(value, minimum=1):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError
    return value


def _manual(home):
    # 保留以前手动建立的未归档群，仅按原 ID 试聊，禁止按同名归并。
    path = home / "managed.json"
    if path.is_file() and not path.is_symlink():
        return {gid: room["title"] for gid, room in json.loads(path.read_text())["groups"].items()
                if gid.startswith("local-")}
    return {}


def _catalog(home, *, stats=True):
    archive = home / "archive.sqlite3"
    groups, links = {}, {}
    if exists(archive) and not archive.is_symlink():
        with closing(readonly(archive)) as db:
            # 跟踪页定时刷新只需要群 ID 和名字，避免每次统计所有消息。
            query = """
                SELECT g.group_id,g.group_name,count(m.id),min(m.timestamp),max(m.timestamp),
                (SELECT count(*) FROM members p WHERE p.account_id='main' AND p.group_id=g.group_id)
                FROM groups g LEFT JOIN messages m USING(account_id,group_id)
                WHERE g.account_id='main' AND g.kind='group' GROUP BY g.account_id,g.group_id ORDER BY max(m.timestamp) DESC
            """ if stats else """SELECT group_id,group_name,0,NULL,NULL,0 FROM groups
                                WHERE account_id='main' AND kind='group'"""
            for gid, title, count, first, last, members in db.execute(query):
                groups[gid] = dict(id=gid, title=title, messages=count, members=members, first=first, last=last)
            links = relay.homepage_links(db)
    # 原文对账前合计两边的时间和消息数。对账后 PG 已把临时消息移到主群，不能再加收件箱总数。
    for local, primary in links.items():
        if primary not in groups:
            continue
        room = groups[primary]
        room["desktop_id"] = local
        other = groups.pop(local, None)
        if other and other["messages"]:
            room["messages"] += other["messages"]
            for key, choose in (("first", min), ("last", max)):
                room[key] = choose(room[key], other[key]) if room[key] is not None else other[key]
    for gid, title in _manual(home).items():
        if gid not in links:
            groups.setdefault(gid, dict(id=gid, title=title, messages=0, members=0, first=None, last=None))
    for live in inbox.rooms(home, stats=stats):
        if live["id"] not in links:
            groups.setdefault(live["id"], live)
    return sorted(groups.values(), key=lambda room: room["last"] or 0, reverse=True)


def _local_only(home, gid):
    if not inbox.title(home, gid):
        return False
    with sharing.group_archive(home, gid) as db:
        return db is None


def _chat(home, gid, title, thread, question, desktop_id=None):
    from .inference_priority import realtime
    config = dict(account_id=Offline.account_id, transport="desktop", live_send=False,
                  groups={gid: dict(title=title, enabled=True, persona="friend")},
                  personas={"friend": friend(home=home)})
    with autonomous.budget(42), tracking.Trace(home, gid, "chat", question, thread) as trace, \
            realtime(home, trace=trace):
        bot = scoped_agent(home, gid, config, lambda: config, Offline(), trace=trace,
                           homepage_local=desktop_id)
        reply = bot.preview_reply(gid, question, turns=tracking.turns(
            home, gid, thread, aliases=(desktop_id,) if desktop_id else ()), quote_reply="")
        if reply["status"] != "preview":
            trace.status = reply["status"]
    return tracking.detail(home, gid, trace.id)


def generate_profile(home, gid, person, *, timeout=42):
    from . import profiles
    name = profiles.member_name(home, gid, person)
    with autonomous.budget(timeout), tracking.Trace(home, gid, "profile", "生成画像 · " + name) as trace:
        preview = profiles.preview(home, gid, person, models.complete, detailed=True)
        trace.answer = json.dumps(preview["fields"], ensure_ascii=False)
        trace.hits = preview["sample_count"]
        replies, adjacent = preview["reply_count"], preview["adjacent_count"]
        trace.step("profile_samples", {"本人发言": trace.hits - preview["mention_count"] - replies - adjacent,
                                       "群友引用": replies, "紧邻互动": adjacent,
                                       "群友提及": preview["mention_count"], "手动保留": preview["fixed"],
                                       "本人发言天数": preview.get("sample_days"), "分项分析": preview.get("detailed", []),
                                       "各项依据": {k: len(v) for k, v in preview["evidence"].items()}})
    return dict(preview, trace_id=trace.id)


def _context(home, gid, row_id, aliases=()):
    # 临时和正式消息都用全库唯一行号。按合并后的时间线向前、向后各取六条。
    with sharing.group_archive(home, gid) as db:
        groups = (gid, *aliases)
        marks = ",".join("?" for _ in groups)
        cols = ("SELECT id,timestamp,position,sender_name,content,type FROM messages "
                f"WHERE account_id='main' AND group_id IN ({marks})")
        if db is None or not (row := db.execute(cols + " AND id=?", (*groups, row_id)).fetchone()):
            raise PermissionError
        values = (*groups, row["timestamp"], row["position"], row_id)
        before = db.execute(cols + """ AND (timestamp,position,id)<(?,?,?)
             ORDER BY timestamp DESC,position DESC,id DESC LIMIT 6""", values).fetchall()
        after = db.execute(cols + """ AND (timestamp,position,id)>(?,?,?)
             ORDER BY timestamp,position,id LIMIT 6""", values).fetchall()
        return [dict(r) for r in [*reversed(before), row, *after]]


def _display_note(note):
    from .profiles import note_context
    return dict(note, excluded=bool(note["body"] and not note_context(note)))


def execute(home, action, data):
    nickname_base = None
    note_only = action == "save" and isinstance(data, dict) and "note" in data
    identity_only = action == "save" and isinstance(data, dict) and "changes" in data
    if action == "save" and not note_only and not identity_only and isinstance(data, dict) and "nickname_base" in data:
        data = data.copy()
        nickname_base = data.pop("nickname_base")
    required = {"person", "note", "version"} if note_only else ACTIONS.get(action)
    if note_only and "shared" in data:
        required.add("shared")
    if identity_only:
        required = {"person", "changes", "version"}
    if (required is None or not isinstance(data, dict)
            or set(data) != required | ({"group"} if action != "state" else set())):
        raise ValueError
    if home.is_symlink() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise PermissionError
    if action == "state":
        return {"groups": _catalog(home), "assistant_name": ASSISTANT_NAME}
    rooms = {r["id"]: r for r in _catalog(home, stats=False)}
    mapping = {gid: gid for gid in rooms}
    mapping.update({r["desktop_id"]: gid for gid, r in rooms.items() if r.get("desktop_id")})
    requested = _text(data["group"], 256)
    if action == "records":
        from . import records
        if requested != "*" and requested not in mapping:
            raise PermissionError
        return records.listing(home, rooms, mapping, mapping.get(requested, requested), data)
    if action != "traces" or requested != "*":
        if requested not in mapping:
            raise PermissionError
        gid = mapping[requested]
        title = rooms[gid]["title"]
        local = rooms[gid].get("desktop_id")
        aliases = (local,) if local else ()
        mapping = {key: gid for key in (gid, *aliases)}
    if action == "original":
        from . import records
        return records.original(home, gid, aliases, _num(data["id"]))
    if action == "traces":
        page = _num(data["page"], 0)
        if page > 5000:
            raise ValueError
        if not mapping:
            return dict(total=0, sent=0, items=[])
        result = tracking.listing(home, mapping, data["kind"], page)
        for row in result["items"]:
            row["group_id"] = mapping[row["group_id"]]
            row["group_title"] = rooms[row["group_id"]]["title"]
        return result
    if action in ("history", "chat"):
        thread = data["thread"]
        if not isinstance(thread, str) or not re.fullmatch("[a-f0-9]{32}", thread):
            raise ValueError
        if action == "history":
            return tracking.history(home, gid, thread, 50, aliases=aliases)
        return _chat(home, gid, title, thread, _text(data["question"], 1200), local)
    if action == "detail":
        result = tracking.detail(home, gid, _text(data["id"], 32), aliases=aliases)
        return dict(result, group_id=gid, group_title=title)
    if action == "context":
        if _local_only(home, gid):
            return inbox.lookup(home, gid, row_id=_num(data["id"]))
        return _context(home, gid, _num(data["id"]), aliases)
    if action == "search":
        query = _text(data["query"], 240)
        with autonomous.budget(42), tracking.Trace(home, gid, "search", query) as trace:
            if _local_only(home, gid):
                hits = inbox.lookup(home, gid, query=query)
            else:
                hits = sharing.group_search(home, query, group_id=gid, limit=12, embed=models.embed,
                                            homepage_local=local)
            rows = [{key: h[key] for key in ("id", "timestamp", "sender_name", "content", "context", "similarity")}
                    for h in hits]
            trace.step("search", {"rows": rows, "query": query})
            trace.answer = f"找到 {len(rows)} 个相关片段"
        return dict(rows=rows, trace_id=trace.id)
    from . import profiles
    if action == "members":
        return profiles.members(home, gid)
    person = _num(data["person"])
    if action == "profile":
        member = profiles.get(home, gid, person, with_note=True)
        member["note"] = _display_note(member["note"])
        return member
    if action == "generate":
        return generate_profile(home, gid, person)
    version = _num(data["version"], 0)
    if identity_only:
        return profiles.update_identity(home, gid, person, data["changes"], version)
    if note_only:
        return _display_note(profiles.save_note(home, gid, person, data["note"], version, shared=data.get("shared", False)))
    if action == "save":
        return profiles.save(home, gid, person, data["fields"], version, evidence=data["evidence"],
                             nickname_base=nickname_base)
    return profiles.reset(home, gid, person, version)


def main():
    os.umask(0o077)
    try:
        result = execute(HOME, sys.argv[1], json.load(sys.stdin))
        out = dict(code=200, result=result)
    except PermissionError as exc:
        info = tracking.failure(exc)
        out = dict(code=403, message="记录不属于当前群或群已不可用",
                   _diag=dict(error_type=info["error_type"], stage=info["stage"]))
    except (ValueError, TypeError) as exc:
        if type(exc).__name__ == "VersionConflict":
            out = dict(code=409, message=str(exc))
        else:
            out = dict(code=400, message="请检查输入内容或群成员的可用记录")
    except Exception as exc:
        info = tracking.failure(exc)
        out = dict(code=503, message="操作未完成，请查看调用跟踪或稍后重试",
                   _diag=dict(error_type=info["error_type"], stage=info["stage"]))
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
