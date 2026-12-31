"""离线重放桌面/试聊历史。纯只读，未接入发送端、在线 trace 或画像写入。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from . import safety, activity, agent, autonomous, dialogue, inbox, memory, models, postgres, reasoning, speaker, voice


def load(home, pg, start, stop):
    def connect(name):
        db = sqlite3.connect((home/(name+".sqlite3")).as_uri()+"?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    with closing(connect("traces")) as db:
        rows = [dict(x) for x in db.execute("""
            SELECT runs.rowid n,* FROM runs LEFT JOIN desktop_replies ON runs.id=run_id
            WHERE stamp>=? AND stamp<? AND kind IN ('desktop','chat') ORDER BY stamp,n""", (start,stop))]
        attempts = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
            attempts = {r["run_id"]: dict(r) for r in db.execute(
                "SELECT run_id,scope,task,source FROM attempts")}
    with closing(connect("secondary")) as db:
        bots = dict(db.execute("SELECT gid,nickname FROM desktop_live UNION ALL SELECT gid,nickname FROM desktop_rooms"))
        tasks = db.execute("SELECT * FROM bot_delivery WHERE stamp>=? AND stamp<? AND kind='reply'", (start,stop)).fetchall()
    bubbles = [dict(r) for r in pg.execute("""SELECT e.local_gid,e.event_id,m.sender_name,m.content,m.id,m.timestamp
        FROM desktop_events e JOIN messages m ON e.message_row=m.id WHERE m.account_id='main'
        AND m.timestamp>=? AND m.timestamp<? ORDER BY m.timestamp,m.id""", (start,stop))]
    sources = {(inbox._scope(r["local_gid"]), agent._hash("reply",r["event_id"])):r for r in bubbles}
    by_event = {(inbox._scope(r["local_gid"]), r["event_id"]): r for r in bubbles}
    # 优先使用 attempts(run_id, scope, task, source) 精确关联，彻底避免多群并行时跨群错配。
    for row in rows:
        att = attempts.get(row["id"])
        if not att:
            continue
        src = by_event.get((att["scope"], att["source"])) or sources.get((att["scope"], att["task"]))
        if src:
            row["source"] = src
    local_to_group = {}
    for row in rows:
        if "source" in row:
            local_to_group[row["source"]["local_gid"]] = row["group_id"]
    for gid_row in pg.execute("SELECT local_gid, main_gid FROM desktop_groups WHERE main_gid IS NOT NULL"):
        local_to_group.setdefault(gid_row[0], gid_row[1])
    for task in tasks:
        src = sources.get((task["scope"], task["task"]))
        if not src:
            continue
        expected_gid = local_to_group.get(src["local_gid"], src["local_gid"])
        candidates = [
            r for r in rows
            if "source" not in r and r["delivery"] == task["status"]
            and r["delivery_stamp"] is not None
            and r["group_id"] in (src["local_gid"], expected_gid)
            and abs(r["delivery_stamp"] - task["stamp"]) < 3
        ]
        if len(candidates) == 1:
            candidates[0]["source"] = src
    # 旧版跳过的引用没有投递任务。只在同群、同作者、同一时间窗唯一时复核。
    rooms = {}
    for row in rows:
        if "source" in row:
            rooms.setdefault(row["group_id"],set()).add(row["source"]["local_gid"])
    for row in rows:
        if row["trigger"] != "引用" or row["delivery"] != "skipped":
            continue
        allowed = rooms.get(row["group_id"],set())
        candidates = [x for x in bubbles if len(allowed)==1 and x["local_gid"] in allowed
                      and row["sender"] == x["sender_name"] and 0 <= row["stamp"]-x["timestamp"] <= 60
                      and dialogue.split_quote(x["content"])[0] == row["question"]]
        if len(candidates) != 1:
            continue
        src = candidates[0]
        local = src["local_gid"]
        quote = dialogue.split_quote(src["content"])[1]
        if not quote or quote[0].casefold() not in (bots[local].casefold(),voice.ASSISTANT_NAME.casefold()):
            continue
        prior = [r for r in rows if r.get("source",{}).get("local_gid")==local and r["delivery"] in ("sent","unknown")
                 and r["delivery_stamp"] is not None and r["delivery_stamp"]<=src["timestamp"]
                 and (r["sent_text"] or r["answer"])==quote[1]]
        prior_bubbles = [x for x in bubbles if x["timestamp"]<src["timestamp"]]
        row["quote_check"] = ("unverified" if len(prior)!=1 else
                              proof(prior_bubbles,bots,local,quote[1],prior[0]["delivery_stamp"]))
    return rows, bubbles, bots


def proof(bubbles, bots, local, answer, stamp):
    """事后评价与生成完全分离。引用只说明群里出现过原文，不能升级为投递成功。"""
    if not answer or not stamp or local not in bots:
        return "none"
    matched, exact, quoted = 0, 0, False
    for bubble in bubbles:
        if bubble["local_gid"] != local:
            continue
        line, quote = dialogue.split_quote(bubble["content"])
        if bubble["sender_name"] == bots[local] and abs(stamp-bubble["timestamp"]) <= 60 and line == answer:
            matched += 1
            exact += abs(stamp-bubble["timestamp"]) < 3
        if bubble["timestamp"] >= stamp and quote and quote[0] in {bots[local],voice.ASSISTANT_NAME} and quote[1] == answer:
            quoted = True
    return "bubble" if matched == 1 or exact == 1 else "ambiguous" if matched else "quoted" if quoted else "none"


class _Counter:
    kind = "desktop"
    calls = inputs = 0

    def record(self, route, payload, result, started, failure):
        self.calls += 1
        self.inputs += int((result.get("usage") or {}).get("prompt_tokens") or 0)

    def step(self, event, data):
        pass


@contextmanager
def _meter(enabled):
    """执行与桌面相同的预算，不向线上跟踪表写入回放。"""
    counter = _Counter()
    token = models.active.set(counter) if enabled else None
    try:
        yield counter
    finally:
        if token is not None:
            models.active.reset(token)


def replay(home, pg, rows, bubbles, bots, *, real, selected=(), archive=False, chain=False):
    from . import continuity, relay
    generated = {}
    if archive and not real:
        raise ValueError("重新查档需与 --real 同用")
    directories, prior = {}, {}
    for row in rows:
        n, gid, now = row["n"], row["group_id"], row["stamp"]
        src = row.get("source", {})
        local = src.get("local_gid", gid)
        steps = json.loads(row["steps"])
        speaker_name = row["sender"] or ""
        key = (gid, speaker_name, row["thread"])
        old = row["sent_text"] or row["answer"] or ""
        q = row["question"]
        started = time.monotonic()
        entry = dict(n=n, kind=row["kind"], delivery=row["delivery"], old=old, draft=row["answer"],
                     question=q, inputs=len(steps), linked=bool(src), prior_status=row["status"],
                     proof=proof(bubbles,bots,local,old,row["delivery_stamp"]), quote_check=row.get("quote_check"))
        key = (key, local)
        earlier = [x for x in prior.get(key, []) if x[0] <= now]
        if earlier and row["kind"] == "desktop" and (not speaker_name or now-earlier[-1][0]>=dialogue.WINDOW):
            earlier = []
        raw_quote = dialogue.split_quote(src.get("content",""))[1]
        quote = raw_quote
        chained_quote = None
        if raw_quote:
            matches = [i for i,x in enumerate(earlier) if x[2].strip()==raw_quote[1].strip()]
            earlier = earlier[:matches[0]+1] if len(matches)==1 and row["trigger"]=="引用" else []
            if chain and earlier and generated.get(earlier[-1][3]):
                chained_quote = generated[earlier[-1][3]]
        if row["delivery"] == "sent" or row["kind"] == "chat" and row["status"] == "ok":
            prior[key] = (earlier + [(row["delivery_stamp"] or now, q, old, n)])[-dialogue.MAX_TURNS:]
        elif any(x["event"]=="dialogue" and x["data"].get("decision") in ("转向","结束") for x in steps):
            prior.pop(key, None)
        if selected and n not in selected:
            continue
        if row["delivery"] == "skipped" or (row["trigger"] == "追问" and dialogue._STOP.fullmatch(q.strip())):
            yield dict(entry, decision="silent", result="")
            continue
        if not q.strip():
            yield dict(entry, decision="empty", result="")
            continue
        if gid not in directories:
            directories[gid] = speaker.Directory(home, pg, gid)
        directory = directories[gid]
        quote_reply_val = ""
        cited_msg_val = None
        if raw_quote:
            assistant_quote, peer_quote = dialogue.classify_quote(raw_quote, bots.get(local, ""))
            if assistant_quote:
                # 先用原始引用完成历史和回执核验，核验通过后再应用 --chain 链式替换，防合法链式引用误静音。
                if (any(x[2].strip() == assistant_quote.strip() for x in earlier)
                        or dialogue.confirmed(home, local, assistant_quote, before=now)):
                    quote_reply_val = chained_quote or assistant_quote
                    if chained_quote:
                        quote = (raw_quote[0], chained_quote)
                else:
                    yield dict(entry, decision="silent", result="", reason="unverified_quote")
                    continue
            elif row["trigger"] == "提及" and peer_quote:
                cited_msg_val = (peer_quote[0], peer_quote[1])
        recent, evidence, events = [], {}, []
        local_bubbles = [x for x in bubbles if x["local_gid"] == local]
        verified_reply_events = inbox.reply_events(home, local, [x["event_id"] for x in local_bubbles])
        bot_ids = {x["id"] for x in local_bubbles if x["event_id"] in verified_reply_events}
        def before(r):
            return (r.get("timestamp") is not None and r["timestamp"] <= now
                    and r.get("id") != src.get("id") and r.get("id") not in bot_ids
                    and not r.get("assistant") and r.get("sender_name") != bots.get(local))

        for step in steps:
            d = step["data"]
            if d.get("group_id", gid) != gid:
                # 跟踪中的群标志可能已脱敏。重新查档时这些旧材料均不使用。
                if archive and d["group_id"] == safety.redact(gid):
                    continue
                raise PermissionError("跟踪串群")
            if archive:
                continue
            if step["event"] == "recent":
                recent = [dict(r, id=r.get("id"), sender_id="") for r in d["rows"] if before(r)]
            if step["event"] == "search":
                for item in d["rows"]:
                    if item.get("kind") or not before(item) or not item.get("id") or safety.untrusted(item["content"]):
                        continue
                    evidence[item["id"]] = dict(item, context="", person=d.get("person"), evidence_ids=[item["id"]])
        from . import harness
        lookup = harness.Services()
        if quote_reply_val:
            origin = dialogue.quoted_origin(home, local, gid, assistant_quote, now)
            original, orig_sender = ("", "") if origin is None else origin
            if origin is None or (original and earlier and earlier[-1][1] != original):
                earlier = []
                quote_reply_val = assistant_quote
            if original and not earlier:
                lookup.request = dialogue.Request(src.get("event_id", ""), speaker_name, q, "引用",
                                                  quoted_question=original, quoted_sender=orig_sender)
        lookup.directory = lambda: directory
        lookup.sender = "display:"+speaker_name if speaker_name else "unknown" if row["kind"] == "desktop" else None
        secondary = None
        if archive and local != gid and local in bots:
            title = pg.execute("SELECT title FROM desktop_groups WHERE local_gid=?", (local,)).fetchone()
            if title and relay.resolve_reply_group(pg,local,title[0],bots[local],home=home) == gid:
                secondary = local
        def latest(*, now, window, limit):
            if not archive:
                return recent
            groups = [gid, secondary] if secondary else [gid]
            lo, hi = window or (0, int(now))
            data = pg.execute("""
                SELECT id,timestamp,sender_name,sender_id,content FROM messages
                WHERE account_id='main' AND group_id=ANY(?::text[]) AND content<>''
                AND timestamp>=? AND timestamp<? ORDER BY timestamp DESC,position DESC,id DESC LIMIT ?
                """, (groups,lo,min(hi,int(now)),limit))
            return [dict(r,assistant=r["id"] in bot_ids) for r in reversed(data.fetchall())
                    if r["id"]!=src.get("id")]
        lookup.latest = latest
        if archive:
            lookup.stats = lambda d, f, t, w: activity.compute(pg,gid,d,f,t-1,w)
        def replay_step(*, command, question, window, now, targets, visible, hint, dated=()):
            if not archive:
                rows = [x for x in evidence.values() if x["timestamp"]<now and
                        (not window or window[0]<=x["timestamp"]<window[1])]
                if "person" in command:
                    rows = [x for x in rows if directory.lookup(x["sender_name"]).person==command["person"]]
                return rows[:48], {}
            from . import research
            start, end = window or (None, None)
            blocked = bot_ids | {src.get("id")}
            return research.step(pg, group_id=gid, secondary=secondary, question=question,
                now=now-1, command=command, visible=visible, dated=dated, targets=targets, hint=hint,
                embed=models.embed, since=start, until=end, non_evidence=blocked.intersection)
        lookup.step = replay_step
        if real:
            autonomous.attach(lookup_proxy := harness.Services(), home, gid, lambda: None)
            lookup.consult = lookup_proxy.consult
        def trace(event, **data):
            if event not in {"recent","profiles","search"}:
                events.append(dict(event=event, data=data))
        turns = [dict(role=role,content=val) for _,q0,a0,k in earlier
                 for role,val in (("user",q0),("assistant",generated.get(k,a0) if chain else a0)) if val]
        entry.update(chain=chain, paired=bool(secondary), previous=[k for _,_,_,k in earlier])
        try:
            with _meter(real and row["kind"]=="desktop") as meter, autonomous.budget(48), safety.guard_history() as copied_instruction:
                candidate = harness.run(
                    group_id=gid, room={}, persona=voice.friend(home=home), question=q, reply=True,
                    recent_rows=lambda: [], services=lookup, generate=models.complete if real else lambda _: old or "暂无原答。",
                    now=now, turns=turns, profiles=None, trace=trace,
                    quote_reply=quote_reply_val, cited_message=cited_msg_val)
                result, used, count = candidate.text, candidate.evidence, candidate.recent
                if copied_instruction(result) or safety.violation(result):
                    raise reasoning.Blocked("unsafe_output")
            generated[n] = result
            yield dict(entry, calls=meter.calls, inputs_used=meter.inputs, decision="compose", elapsed_ms=round((time.monotonic()-started)*1000), result=result, trace=events, used=used, recent=count, archive=archive,
                       quote=quote, changed=result != old)
        except models.RejectedResponse as exc:
            if hasattr(exc,"phase") and not any(e["event"] == "reply_refused" and e["data"].get("phase") == exc.phase for e in events):
                trace("reply_refused",phase=exc.phase)
            yield dict(entry, decision="blocked", result="", reason="model_response", trace=events)
        except reasoning.Blocked as exc:
            yield dict(entry, decision="blocked", result="", reason=str(exc), trace=events)
        except Exception as exc:
            yield dict(entry, decision="error", error=type(exc).__name__, trace=events)


if __name__ == "__main__":
    from .settings import replay_cli
    raise SystemExit(replay_cli())
