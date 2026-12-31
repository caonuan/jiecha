"""当前选中群的发信端。只有监听主线程能操作桌面，模型在后台生成纯文字。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import select
import socket
import sqlite3
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

from . import autonomous, burst, dialogue, inbox, media_query, moderation, relay, safety, settings, tasks, tracking, websearch
from .scope import scoped_agent
from .inference_priority import realtime
from .transport import mention_body, packet, submit_reply
from .voice import ASSISTANT_NAME, friend


def addressed(text, nickname, *, sidebar=False):
    """常驻监听只接收入站。优先匹配副号称呼，侧栏明确指向单条消息时兼容其他群名片。"""
    names = sorted({nickname, ASSISTANT_NAME}, key=len, reverse=True)
    target = "|".join(re.escape(n) for n in names if n)
    # 微信选人时在昵称后插入 U+2005，前面可以紧贴正文。兼容单独 @ 和普通分隔符。
    pattern = rf"[@＠](?:{target})(?=$|[\s，。！？、：；,!?:;])"
    body, count = re.subn(pattern, "", text, flags=re.IGNORECASE)
    if not count:
        if not sidebar or nickname == ASSISTANT_NAME:
            return None
        # 这是会话级提示，只有能唯一定位新入站时才能用。不能据此给整个群永久改名。
        candidates = list(re.finditer(r"[@＠]([^@＠\n\u2005]{1,128})\u2005", text))
        direct = [m for m in candidates if m[1].strip().casefold() not in {"所有人", "all", "everyone"}]
        if not direct:
            return None
        if len(direct) == 1:
            m = direct[0]
            body = text[:m.start()] + text[m.end():]
    return body.strip() or "在吗？"


def pin(db, nickname):
    """由本人指定副号群昵称。群消息不能修改此绑定。"""
    if not mention_body(f"@{nickname}\u2005测试", nickname) or len(nickname) > 128:
        raise ValueError
    gid, title = db.execute("SELECT gid,title FROM desktop_listener").fetchone()
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_live(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),gid TEXT,title TEXT,nickname TEXT)""")
        db.execute("INSERT INTO desktop_live VALUES(1,?,?,?)", (gid, title, nickname))


def binding(db, gid=None):
    row = db.execute("""SELECT gid,title,nickname FROM desktop_listener
        JOIN desktop_live USING(gid,title)""").fetchone()
    if not row:
        raise PermissionError
    if gid and gid != row[0]:
        row = db.execute("SELECT gid,title,nickname FROM desktop_rooms WHERE gid=?", (gid,)).fetchone()
        if not row:
            raise PermissionError
    return tuple(row)


def sync_assistant_name(db):
    """在创建会话前同步已绑定群，恢复旧库时也不能沿用过期的发件人。"""
    binding(db)  # 没有本人启用的默认群时不允许借改名开启发信。
    with db:
        db.execute("UPDATE desktop_live SET nickname=? WHERE nickname<>?", (ASSISTANT_NAME, ASSISTANT_NAME))
        db.execute("UPDATE desktop_rooms SET nickname=? WHERE nickname<>?", (ASSISTANT_NAME, ASSISTANT_NAME))


class Pipe:
    account_id = "secondary"
    simulated = False
    verifies_mentions = False
    requires_receipt = True

    def __init__(self, gid, title, exchange):
        self.gid, self.title, self.exchange = gid, title, exchange
        self.details = {}
        self.recheck = None
        self.verified_quote = False
        self.source = self.receipt = self.quoted = self.pending_echo = None

    @contextmanager
    def replying(self, req, recheck=None):
        # 每次都引用触发本轮问答的入站气泡，不能沿用首轮提及或被群友引用的旧回答。
        self.details = {}
        self.source = req.event_id
        self.verified_quote = bool(req.native_quote)
        self.recheck = recheck
        self.quoted = None
        try:
            yield
        finally:
            self.source = None
            self.verified_quote = False
            self.recheck = None

    def send(self, group_id, title, text, expires):
        self.pending_echo = None
        if self.source and safety.violation(text):
            self.details = dict(stage="sensitive_output")
            return "blocked"
        if (group_id, title) != (self.gid, self.title) or time.time() >= expires:
            return "blocked"
        request = dict(op="send", title=title, text=text, expires=expires)
        if self.source:
            request["reply_to"] = self.source
            if self.verified_quote:
                request["verified_quote"] = True
            reply = submit_reply(self.exchange, request, self.recheck or (lambda: True))
        else:
            reply = self.exchange(request)
        self.quoted = self.source if reply.get("reply_to") == self.source else None
        self.receipt = reply.get("event_id")
        self.pending_quote = self.source if reply.get("pending_quote") == self.source else None
        self.details = dict(event_id=self.receipt, reply_to=self.quoted, stage=reply.get("stage"),
                            refocused=bool(reply.get("refocused")))
        if reply.get("retries"):
            self.details["retries"] = reply["retries"]
        if reply["status"] == "unknown":
            self.pending_echo = reply.get("pending_echo")
        return reply["status"]

    def archive_unknown(self, db, scope, task, text):
        if self.pending_echo:
            db.execute("""INSERT INTO desktop_echoes(scope,task,bubble_hash,answer_hash)
                          VALUES(?,?,?,?)""",
                       (scope, task, self.pending_echo, hashlib.sha256(text.encode()).hexdigest()))
            if self.pending_quote:
                db.execute("INSERT INTO echo_sources VALUES(?,?,?)", (scope,task,self.pending_quote))

    def archive_sent(self, db, scope, text, stamp):
        # 同一笔事务确认任务、写入发出记录。桌面传输必须提供明确回执且冲突时须校验归属与正文一致，绝不误认证。
        if not self.receipt:
            return False
        nickname = binding(db, self.gid)[2]
        expected_sender = "display:" + nickname
        cur = db.execute(
            """INSERT INTO bot_inbox(scope,event_id,sender,body,stamp) VALUES(?,?,?,?,?)
               ON CONFLICT(scope,event_id) DO NOTHING""",
            (scope, self.receipt, expected_sender, text, stamp),
        )
        if cur.rowcount != 1:
            existing = db.execute(
                "SELECT sender, body FROM bot_inbox WHERE scope=? AND event_id=?",
                (scope, self.receipt),
            ).fetchone()
            if not existing or existing["sender"] != expected_sender or existing["body"] != text:
                return False
        if self.quoted:
            db.execute("INSERT OR IGNORE INTO desktop_replies VALUES(?,?,?)",
                       (scope, self.receipt, self.quoted))
        return True


class Session:
    def __init__(self, home, target, exchange, executor, memory=None, *, allow_web=False):
        self.home = home
        self.allow_web = allow_web
        self.gid, self.title, self.nickname = target
        self.memory = memory or dialogue.Dialogue(self.gid)
        if self.memory.gid != self.gid:
            raise PermissionError
        self.pipe = Pipe(self.gid, self.title, exchange)
        self.executor, self.pending = executor, None
        self.submitter = self.bot()
        self.waiting = deque()
        self.limits = safety.Limits()

    def config(self):
        if inbox.title(self.home, self.gid) != self.title:
            raise PermissionError
        return dict(account_id="secondary", transport="desktop", live_send=True, cooldown_seconds=0,
                    groups={self.gid: dict(title=self.title, enabled=True, persona="friend")},
                    personas={"friend": friend(home=self.home)})

    def bot(self, trace=None):
        return scoped_agent(self.home, self.gid, self.config(), self.config, self.pipe, trace=trace)

    def generate(self, question, event_id):
        req = dialogue.Request(event_id, "unknown", question, "提及")
        return self._respond(req)[1]

    def _respond(self, req, expires=None):
        # 等待工作线程的时间也算在投递期限内。过期任务不再占用推理服务。
        # 给回到原群、打开引用及回读留出时间。排队很久的请求也不能用光投递期限。
        seconds = min(48, expires - time.time() - 4) if expires is not None else 48
        if seconds <= 0 or (req.revised and seconds < 6):
            return "不确定", None
        from .harness.budget import Budget, using
        if req.budget is None:
            req.budget = Budget(end=time.monotonic()+seconds)
        if req.arrived and not req.single and not req.quote and not req.cited and not req.merged:
            wait = 1.1 if (len(req.question) <= 30 and media_query.accepts_attachment(req.question)) else (
                .45 if req.question.endswith(("，", "、", "…", "...", "—")) else 0)
            # 只给可能拆发附件或话没说完的请求留时间，普通问答零等待。
            if wait > 0:
                req.changed.wait(max(0, min(seconds, req.arrived + wait - time.monotonic())))
        if req.changed.is_set():
            return "不确定", None
        archive = {}
        gid = relay.reply_group(self.home, self.gid, self.title, self.nickname, info=archive)

        def current():
            config = self.config()
            config["groups"] = {gid: config["groups"][self.gid]}
            if gid == self.gid and "matched_speakers" in archive:
                config["groups"][gid]["awaiting_speakers"] = True
            return config

        req.local = self.gid
        seconds = min(seconds, req.budget.end-time.monotonic())
        if seconds <= 0:
            return "不确定", None
        req.guard = None
        with (using(req.budget), autonomous.budget(seconds),
              tracking.Trace(self.home, gid, "desktop", req.question, request=req) as trace,
              realtime(self.home, trace=trace)):
            # 先于追问分类，避免把未经检查的提问、引用和昵称交给模型。
            question = req.question
            from . import media
            image = req.cited and media.REFERENCE_TYPES.get(req.cited[1].lower()) == "image"
            if self.allow_web and req.photo is None and (not req.cited or image):
                question = websearch.question(question)
            source = "\n".join([question, req.quote, *req.cited, req.sender])
            from .reasoning import unsafe
            problem = safety.violation(source, request=True) or ("out_of_scope" if unsafe(source) else "")
            if problem:
                trace.status = "blocked"
                trace.step("security", dict(reason=problem))
                return "不确定", None
            decision = "继续"
            details = {}
            # 需判断语境时直接走问答审核，不在判断前登记带副作用的任务。
            review_first = moderation.matches(req.question, req.quote, req.cited)
            # 仅在明确触发修图或包含视频/创作改动意图时才跑成品分类，普通看图问图直接进主循环省一次调用。
            checked_image = False
            media_creation_hint = bool(
                image and req.trigger == "提及"
                and re.search(r"视频|短片|动画|动起来|做成|生成|修图|P图|换背景|去水印|改图", question, re.I)
            )
            if getattr(settings, "TASKS_ENABLED", False) and not review_first and (req.photo is not None or media_creation_hint):
                from . import photo_edit
                if problem := self.limits.admit(req.sender, source):
                    trace.status = "blocked"
                    trace.step("security", dict(reason=problem))
                    return "不确定", None
                checked_image = True
                self.config()
                kind = tasks.output_kind(question)
                fallback = ""
                if kind is None and req.photo is not None and tasks.clear_static_image(question):
                    kind, fallback = "IMAGE", "static_rule"
                trace.step("media_intent", dict(kind=kind or "unavailable", **({"fallback": fallback} if fallback else {})))
                if kind == "VIDEO":
                    trace.step("finish", dict(text=tasks.NO_VIDEO))
                    return "继续", tasks.NO_VIDEO
                if req.photo is not None:
                    if kind != "IMAGE" and not req.photo.get("clarify"):
                        receipt = "没确认你要修改静态图片，这次没提交任务。"
                    else:
                        try:
                            receipt = photo_edit.register(self.home, (self.gid, self.title, self.nickname), req)
                        except (OSError, ValueError, sqlite3.Error):
                            receipt = "修图没登记成功，稍后重新引用一下。"
                        trace.step("task", dict(action="photo_edit"))
                    trace.step("finish", dict(text=receipt or "已登记"))
                    return "继续", receipt

            def matches_native():
                proof = req.native_quote
                if not proof or proof.group != gid or req.startup_quote_at is not None:
                    return False
                text, quoted = dialogue.split_quote(proof.body)
                return (req.quote and dialogue.classify_quote(quoted, self.nickname)[0] == req.quote
                        and req.question == (addressed(text, self.nickname) or text)
                        and proof == dialogue.pending_quote(self.home, self.gid, req.event_id, req.sender,
                                                           proof.body, proof.receipt, now=time.time()))

            if req.quote:
                if req.startup_quote_at is not None:
                    details["startup_quote"] = True
                if dialogue.confirmed(self.home, self.gid, req.quote, info=details,
                                      startup_quote_at=req.startup_quote_at):
                    details.setdefault("quote_receipt", "sent")
                    arrived = time.time() - (time.monotonic() - req.arrived if req.arrived else 0)
                    origin = dialogue.quoted_origin(
                        self.home, self.gid, gid, req.quote, arrived, startup=req.startup_quote_at)
                    original, orig_sender = ("", "") if origin is None else origin
                    if origin is None or (original and req.history and req.history[-1][0] != original):
                        req.history = req.lineage = ()
                    req.quoted_question = original if not req.history else ""
                    req.quoted_sender = orig_sender if not req.history else ""
                    details["quote_linked"] = bool(req.history or req.quoted_question)
                elif matches_native():
                    # 仅凭本条原生引用接话，不能把未知投递升级为已发或继承上一人的会话。
                    req.history = req.lineage = ()
                    req.parent = ""
                    req.quoted_question = req.native_quote.original
                    req.quoted_sender = req.native_quote.sender
                    details.update(quote_receipt="native_pending", quote_linked=True)
                else:
                    details["quote_receipt"] = "unverified"
                    decision = "不确定"
            # 未通过本地回执核验的旧引用没有调用模型，不计入有效提问额度。
            if decision == "继续":
                if not checked_image and (problem := self.limits.admit(req.sender, source)):
                    trace.status = "blocked"
                    trace.step("security", dict(reason=problem))
                    return "不确定", None
                if req.trigger == "追问":
                    try:
                        with autonomous.budget(6):
                            decision = dialogue.classify(req)
                    except (TimeoutError, RuntimeError, ValueError, OSError, sqlite3.Error):
                        decision = "不确定"
            trace.step("dialogue", dict(trigger=req.trigger, decision=decision, seconds=req.elapsed, queue_ms=req.queue_ms, **details))
            if decision != "继续":
                return decision, None
            trace.step("archive", dict(linked=gid != self.gid, **archive))
            extra_len = len(req.quote) if req.quote else (sum(len(s) for s in req.cited) if req.cited else 0)
            all_events = (req.event_id, *req.merged)
            bot = scoped_agent(self.home, gid, current(), current, self.pipe, trace=trace,
                               exclude_event=(self.gid, req.event_id, self.nickname),
                               exclude_events=all_events, sender=req.sender, allow_web=self.allow_web, request=req)
            if len(question) > 2000 or len(question) + extra_len > 4000:
                return decision, "这条有点长，分几段发我吧。"
            try:
                receipt = None if req.native_quote or review_first else tasks.intake(self.home, self.gid, self.title, req)
            except (OSError, ValueError, sqlite3.Error):
                receipt = "这条任务没能登记，请稍后再试。"
            if receipt:
                trace.step("task", dict(action="intake"))
                trace.step("finish", dict(text=receipt))
                return decision, receipt
            result = bot.preview_reply(gid, question, turns=req.turns(gid), event_id=req.event_id,
                                       exclude_events=all_events,
                                       quote_reply=req.quote, cited_message=req.cited or None)
            if bot.invalidated:
                return "不确定", None
            version = (req.event_id,req.sender,req.question,req.merged,req.quote,req.cited,req.media_after)
            def validate_before_send():
                if req.changed.is_set() or version != (
                        req.event_id,req.sender,req.question,req.merged,req.quote,req.cited,req.media_after):
                    raise PermissionError("revision_changed")
                if relay.reply_group(self.home,self.gid,self.title,self.nickname,info={}) != gid:
                    raise PermissionError("binding_changed")
                if details.get("quote_receipt") == "native_pending":
                    if not matches_native():
                        raise PermissionError("receipt_changed")
                elif req.quote and not dialogue.confirmed(self.home,self.gid,req.quote,startup_quote_at=req.startup_quote_at):
                    raise PermissionError("receipt_changed")
                bot.check_dependencies()
            req.guard = validate_before_send
            if result["status"] == "preview":
                return decision,result["text"]
            # 只给出本轮真实的失败原因，不放行未通过核验的草稿或暴露内部材料。
            reason = next((step["data"].get("reason") for step in reversed(trace.steps)
                           if step["event"] in ("failed", "blocked")), "")
            if reason in ("new_target", "unknown_member"):
                return decision, "你指的是哪位？用群里的称呼点一下就行。"
            if reason in ("unverified_reply", "audit_rejected", "review_denied", "draft_review"):
                return decision, "这次没核对清楚。你最想了解的是哪一点？"
            if reason in ("budget", "decision_limit"):
                return decision, "这条没能在时限内处理完，先看哪一部分？"
            if reason == "ambiguous_supplement":
                return decision, "群里有重名，我没法确认刚才几条是不是同一个人发的。能合在一条里说吗？"
            if reason == "privacy_timeout" or any(
                    step["event"] == "failed" and step["data"].get("error_type") == "TimeoutError"
                    for step in trace.steps):
                return decision, "这次处理超时了，没能核实清楚。"
            if reason == "privacy_unavailable":
                return decision, "这次没能确认可以查哪些资料，暂时核实不了。"
            if reason == "generation_failed":
                return decision, "刚才这条没处理完，没能生成完整答复。"
            if req.trigger == "追问":
                return "不确定", None
            return decision, "刚才这条没处理完整，你想先看哪一点？"

    def _plan(self, event, stamp):
        if event["sender"] == "self" or "media" in event:
            return None
        env = dialogue.parse_event(event, self.nickname, address_fn=addressed)
        if env.direct_only and not env.direct_body:
            return None
        if env.startup_quote_at is not None:
            # 这类候选不能降级成普通追问，也不能在核实前更新连续对话记忆。
            if not env.quote_reply or not env.body or "@" in env.body or "＠" in env.body:
                return None
            return dialogue.Request(env.event_id, env.sender, env.body, "引用", quote=env.quote_reply,
                                    startup_quote_at=env.startup_quote_at)
        if env.cited_message and not env.direct_body:
            # 引用别人的发言，不能把引用里的旧 @ 当成本轮提及。
            self.memory.pause(env.sender)
            return None
        req = self.memory.plan(dict(event, body=env.body), stamp, env.direct_body, env.quote_reply)
        if req and req.quote:
            req.native_quote = env.native_quote
        if req:
            req.single = bool(env.direct_only or (getattr(settings, "TASKS_ENABLED", False) and tasks.separate(req.question)))
        if env.direct_body and env.photo is not None:
            req.photo = env.photo
        if env.direct_body and env.cited_message:
            # 明确 @ 且引用群友时保留引用目标；引用助手旧答必须走 req.quote 回执核验。
            req.cited = env.cited_message
            req.history, req.parent = (), ""
        return req

    def _update(self, req, *, probe=False):
        return burst.pending(req, self.waiting, probe=probe,
                             addressed=lambda body: addressed(body, self.nickname))

    def _supplement(self, req):
        update = self._update(req)
        if not update:
            return False
        update.apply(req, self.waiting)
        if update.cancel:
            req.changed.set()
            self.memory.finish(req, "结束", None, time.monotonic())
        return True

    def _probe(self, req, candidate, draft):
        with realtime(self.home):
            return burst.classify(req, candidate, draft)

    def _start(self, req, expires, wake):
        future = self.executor.submit(self._respond, req, expires)
        self.pending = future, req, expires
        if wake:
            future.add_done_callback(lambda _: wake.set())

    def tick(self, events, *, selected=True, wake=None):
        # 只接收已提交、已排除回放的入站。按消息顺序应用决策，避免连续追问抢在上个回执前。
        for event in events:
            if len(self.waiting) >= 64:
                print("reply queue full", flush=True)
                break
            self.waiting.append((event, time.monotonic()))
        update = None
        if self.pending:
            future, req, expires = self.pending
            update = self._update(req)
            if update:
                # 不能在运行线程读请求时原地改写。下一次工具授权或模型返回时才停。
                req.changed.set()
        if self.pending and self.pending[0].done():
            future, req, expires = self.pending
            # 其他群的文字已生成时保留任务，待主线程重新核实原群再交给桌面。
            if (not selected and not update and time.time() < expires and not future.cancelled()
                    and not future.exception() and future.result()[1]):
                return
            if (not update and not req.probed and not req.changed.is_set() and req.guard
                    and req.budget and req.budget.available() and req.budget.end - time.monotonic() > 12
                    and not future.cancelled() and not future.exception() and future.result()[1]
                    and (candidate := self._update(req, probe=True))):
                req.probed = True
                probe = self.executor.submit(self._probe, req, candidate, future.result())
                self.pending = probe, req, expires
                if wake:
                    probe.add_done_callback(lambda _: wake.set())
                return
            self.pending = None
            delivery, sent = "failed", None
            details = {}
            started = time.monotonic()
            try:
                if update:
                    update.apply(req, self.waiting)
                    details = {"stage": "cancelled" if update.cancel else "supplement"}
                if update and not update.cancel and expires - time.time() > 6:
                    if req.trace_id:
                        tracking.record_delivery(self.home, req.trace_id, "skipped", None,
                                                 elapsed=0, details=details)
                    req.revised, req.trace_id, req.guard, req.changed = True, "", None, Event()
                    if req.budget and not req.budget.submitted:
                        # 若旧稿在实际查询前就被替换，仍须从头核实新问题。已消耗的调用不返还。
                        req.budget.public = False
                    self._start(req, expires, wake)
                    return
                if req.changed.is_set():
                    decision, text = ("结束" if update and update.cancel else "不确定"), None
                else:
                    decision, text = future.result()
                delivery = "expired" if text else "skipped"
                if selected and text and time.time() < expires:
                    bot = self.submitter
                    if req.trace_id:
                        tracking.attempted(self.home, req.trace_id, text)
                    delivery = "unknown"
                    def recheck():
                        try:
                            with inbox._open(self.home) as (db, state):
                                if not state or binding(db, self.gid) != (self.gid, self.title, self.nickname):
                                    return False
                            if req.guard:
                                req.guard()
                            return True
                        except (PermissionError, OSError, sqlite3.Error):
                            return False
                    with self.pipe.replying(req, recheck):
                        result = bot._deliver(self.gid, text, "reply", req.event_id, expires,
                                              bot._policy(self.gid),guard=req.guard)
                    delivery = result["status"]
                    details = self.pipe.details
                    if delivery == "sent":
                        sent = text
                        sctx = getattr(req, "_social_ctx", None)
                        if sctx:
                            try:
                                from . import social
                                social.commit_turn(
                                    self.home, sctx[0], sctx[1], sctx[2], sent, time.time(),
                                    scene=sctx[3], quoted_bot=sctx[4],
                                )
                            except Exception:
                                pass
                    print("reply", result["status"], req.trigger,
                          "引用" if self.pipe.quoted else "文字", flush=True)
                self.memory.finish(req, decision, sent, time.monotonic())
            except Exception as exc:
                details = tracking.failure(exc)
                print("reply failed", type(exc).__name__, flush=True)
            if req.trace_id:
                try:
                    tracking.record_delivery(self.home, req.trace_id, delivery, sent,
                                             elapsed=round((time.monotonic()-started)*1000),
                                             local=self.gid, event=req.event_id, details=details)
                except Exception as exc:
                    # 记录失败不能重发或阻塞下一条消息。
                    print("trace receipt failed", type(exc).__name__, flush=True)
        while not self.pending and self.waiting:
            event, arrived = self.waiting.popleft()
            age = time.monotonic() - arrived
            if age >= 60:
                print("reply queue expired", flush=True)
                continue
            req = self._plan(event, arrived)
            if req:
                req.arrived = arrived
                self._supplement(req)
                if req.changed.is_set():
                    continue
                req.queue_ms = round(age*1000)
                self._start(req, time.time() + 60 - age, wake)

    def owner(self, request):
        expires = request.get("expires")
        if (request.get("gid") != self.gid or request.get("title") != self.title
                or not isinstance(expires, (int, float))
                or not time.time() < expires <= time.time() + 30):
            return "blocked"
        return self.submitter.owner_text(self.gid, request["text"], request["id"], expires=expires)["status"]


class _WakeSignal:
    """同时支持线程 Event.set/clear/wait 与 select 可监听的管道唤醒。"""

    def __init__(self):
        self._ev = Event()
        self._r, self._w = os.pipe()
        os.set_blocking(self._r, False)
        os.set_blocking(self._w, False)

    def set(self):
        self._ev.set()
        try:
            os.write(self._w, b"1")
        except OSError:
            pass

    def clear(self):
        self._ev.clear()
        try:
            while os.read(self._r, 256):
                pass
        except OSError:
            pass

    def wait(self, timeout=None):
        return self._ev.wait(timeout)

    def fileno(self):
        return self._r

    def close(self):
        for fd in (self._r, self._w):
            try:
                os.close(fd)
            except OSError:
                pass


class Dispatcher:
    """每群一个有序会话。模型可并行，只有已选中并核验过的群能发送。"""

    def __init__(self, home, primary, exchange, pool, server):
        self.home, self.primary = home, primary
        self.exchange, self.pool, self.server = exchange, pool, server
        self.sessions = {}
        self.wake = _WakeSignal()
        self.ready = {}

    def wait(self, timeout):
        """零延迟等待后台任务完成或 owner.sock 到达，避免空闲退避拖慢响应。"""
        if timeout <= 0:
            return
        try:
            select.select([self.server, self.wake], [], [], timeout)
        except (OSError, ValueError):
            self.wake.wait(timeout)

    def close(self):
        self.wake.close()

    def __call__(self, events, active=None):
        self.wake.clear()
        active = active or self.primary
        gid, title, nickname = active
        if gid not in self.sessions:
            self.sessions[gid] = Session(self.home, active, self.exchange, self.pool, allow_web=True)
        session = self.sessions[gid]
        if (session.title, session.nickname) != (title, nickname):
            raise PermissionError("群绑定已变更")
        session.tick(events, wake=self.wake)
        self.ready.clear()
        for key, other in self.sessions.items():
            if key == gid or not other.pending:
                continue
            # 不需回复的判定和过期任务无需切群，留在后台结束并推进本群队列。
            other.tick([], selected=False, wake=self.wake)
            if other.pending and other.pending[0].done():
                self.ready[other.title] = other.pending[2]
        if select.select([self.server], [], [], 0)[0]:
            conn, _ = self.server.accept()
            with conn:
                conn.settimeout(1)
                try:
                    payload = json.loads(conn.recv(32768))
                except Exception as exc:
                    print("owner request parse error", type(exc).__name__, flush=True)
                    try:
                        conn.sendall(packet(dict(status="blocked")))
                    except OSError:
                        pass
                else:
                    try:
                        status = session.owner(payload)
                        conn.sendall(packet(dict(status=status)))
                    except Exception as exc:
                        print("owner request error", type(exc).__name__, flush=True)
                        try:
                            conn.sendall(packet(dict(status="unknown")))
                        except OSError:
                            pass
        return any(s.pending or s.waiting for s in self.sessions.values())


@contextmanager
def channel(home, target, exchange):
    """本机本人专用的同步原文发送口。不排队，不在断线恢复后补发。"""
    tracking.recover(home)
    path = home / "owner.sock"
    if path.is_socket() and not path.is_symlink() and path.stat().st_uid == os.getuid():
        path.unlink()  # 调用方已经持有本机唯一 listener.lock
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server, ThreadPoolExecutor(2) as pool:
        server.bind(str(path))
        try:
            path.chmod(0o600)
            server.listen(1)
            dispatcher = Dispatcher(home, target, exchange, pool, server)
            try:
                yield dispatcher
            finally:
                dispatcher.close()
        finally:
            path.unlink(missing_ok=True)


def send(home, text, request_id):
    room = inbox.room(home)
    if not room or not request_id or not text.strip() or len(text) > 2000:
        raise ValueError
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(35)
        conn.connect(str(home / "owner.sock"))
        conn.sendall(packet(dict(gid=room["id"], title=room["title"], id=request_id,
                                 text=text, expires=time.time()+20)))
        try:
            return json.loads(conn.recv(1024))["status"]
        except (OSError, ValueError, KeyError):
            return "unknown"
