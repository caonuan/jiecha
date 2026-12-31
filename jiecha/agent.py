"""群内应答、主动原文和一次性代拟确认。历史和画像回调只接入当前群。"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .reasoning import RECENT_LIMIT, Blocked, InvalidSource
from .transport import Incoming, MockTransport, Transport, mention_body


_DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS bot_inbox(
         scope TEXT, event_id TEXT, sender TEXT, body TEXT, stamp REAL,
         PRIMARY KEY(scope, event_id)
       )""",
    "CREATE INDEX IF NOT EXISTS bot_latest ON bot_inbox(scope, stamp)",
    "CREATE TABLE IF NOT EXISTS bot_last_suggestion(scope TEXT PRIMARY KEY, stamp REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS bot_drafts(id TEXT PRIMARY KEY, room TEXT, policy TEXT, body TEXT, expires REAL)",
    """CREATE TABLE IF NOT EXISTS bot_delivery(
         scope TEXT, task TEXT, kind TEXT, stamp REAL, status TEXT,
         source_event_id TEXT, receipt_event_id TEXT,
         PRIMARY KEY(scope, task)
       )""",
    "CREATE INDEX IF NOT EXISTS bot_cooldown ON bot_delivery(scope, kind, stamp)",
)
INBOX_SCHEMA = ";\n".join(_DDL_STATEMENTS[:2]) + ";\n"
_SCHEMA = ";\n".join(_DDL_STATEMENTS) + ";\n"
_INIT_LOCK = threading.Lock()
_INIT_DONE: set[tuple[str, int, int]] = set()
_SEND_LOCKS_GUARD = threading.Lock()
_SEND_LOCKS: dict[str, threading.Lock] = {}


def _delivery_has_receipt(db) -> bool:
    return "receipt_event_id" in {r[1] for r in db.execute("PRAGMA table_info(bot_delivery)")}


def _ensure_schema(db):
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA busy_timeout=8000")
    db.execute("PRAGMA trusted_schema=OFF")
    # 在单个写事务内先建基础表、再对旧 5 列表幂等补列，最后建回执索引，避免旧库升级报缺列或并发竞态。
    db.execute("BEGIN IMMEDIATE")
    for stmt in _DDL_STATEMENTS:
        db.execute(stmt)
    cols = {r[1] for r in db.execute("PRAGMA table_info(bot_delivery)")}
    if "source_event_id" not in cols:
        db.execute("ALTER TABLE bot_delivery ADD COLUMN source_event_id TEXT")
    if "receipt_event_id" not in cols:
        db.execute("ALTER TABLE bot_delivery ADD COLUMN receipt_event_id TEXT")
    db.execute("""CREATE INDEX IF NOT EXISTS bot_delivery_receipt
                  ON bot_delivery(scope, receipt_event_id) WHERE receipt_event_id IS NOT NULL""")


def _hash(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def inbox_scope(simulated, account_id, group_id):
    return _hash(simulated, account_id, group_id)


def _result(status, group_id, **fields):
    return {"status": status, "group_id": group_id, **fields}


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 2000 and "\x00" not in value


class Agent:
    def __init__(self, config: dict, state_path: str | Path, *, services=None,
                 search: Callable | None = None, generate: Callable | None = None,
                 transport: Transport | None = None, clock=time.time,
                 reload_config: Callable[[], dict] | None = None,
                 profiles: Callable[[str], list[dict]] | None = None,
                 observe: Callable[[str, dict], None] | None = None, inbox_group=None):
        self.config = config
        self.reload_config = reload_config
        self.inbox_group = inbox_group
        self.profiles, self.observe = profiles, observe
        self.clock = clock
        self.account_id = config["account_id"]
        if not _text(self.account_id):
            raise ValueError("缺少副号标识")
        self.transport = transport or MockTransport(self.account_id)
        self.search, self.generate = search, generate
        self.services = services
        self.check_dependencies = lambda: None
        self.invalidated=False
        self.path = Path(state_path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        self._init_once()

    def _init_once(self):
        st = self.path.stat()
        key = (str(self.path.resolve()), st.st_dev, st.st_ino)
        with _INIT_LOCK:
            if key in _INIT_DONE and st.st_size > 0:
                return
            with self._db(ensure=False) as db:
                _ensure_schema(db)
                db.execute("DELETE FROM bot_drafts WHERE expires <= ?", (self.clock(),))
            st = self.path.stat()
            _INIT_DONE.add((str(self.path.resolve()), st.st_dev, st.st_ino))

    @contextmanager
    def _send_lock(self):
        key = str(self.path.resolve())
        with _SEND_LOCKS_GUARD:
            tlock = _SEND_LOCKS.setdefault(key, threading.Lock())
        lock_path = self.path.with_name(self.path.name + ".send.lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with tlock, os.fdopen(fd, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    @contextmanager
    def _db(self, *, ensure=True):
        if ensure:
            self._init_once()
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=8000")
        db.execute("PRAGMA trusted_schema=OFF")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _room(self, group_id: str) -> dict | None:
        if not _text(group_id):
            return None
        cfg = self.config
        room = cfg.get("groups", {}).get(group_id)
        if (not room or room.get("kind", "group") != "group" or room.get("enabled") is not True
                or cfg.get("paused", False) is not False or room.get("paused", False) is not False
                or self.transport.account_id != self.account_id or cfg["account_id"] != self.account_id):
            return None
        if not self.transport.simulated:
            title = room.get("title")
            if not _text(title) or sum(r.get("title") == title for r in cfg["groups"].values()) != 1:
                return None
        return room

    def _scope(self, group_id):
        return inbox_scope(self.transport.simulated, self.account_id, group_id)

    def _policy(self, group_id, cfg=None):
        cfg = self.config if cfg is None else cfg
        return _hash(self._scope(group_id), cfg.get("account_id"), cfg.get("groups"),
                     cfg.get("personas"), cfg.get("default_persona"), cfg.get("paused"),
                     cfg.get("live_send"), cfg.get("desktop_socket"), cfg.get("transport"),
                     cfg.get("ttl_seconds"), cfg.get("cooldown_seconds"))

    def _ttl(self):
        return max(1, min(int(self.config.get("ttl_seconds", 120)), 3600))

    def _history(self, group_id, limit, exclude=None):
        if not self._room(group_id):
            return []
        excluded = (tuple(dict.fromkeys(e for e in exclude if e))
                    if isinstance(exclude, (list, tuple, set)) else ((exclude,) if exclude else ()))
        with self._db() as db:
            skip = f" AND event_id NOT IN ({','.join('?' for _ in excluded)})" if excluded else ""
            match_expr = (
                "((d.receipt_event_id IS NOT NULL AND d.receipt_event_id=i.event_id)"
                " OR (d.receipt_event_id IS NULL AND d.source_event_id IS NULL AND d.stamp=i.stamp"
                "     AND (SELECT count(*) FROM bot_inbox i2 WHERE i2.scope=i.scope AND i2.stamp=i.stamp)=1"
                "     AND NOT EXISTS (SELECT 1 FROM bot_delivery d2 WHERE d2.scope=d.scope AND d2.receipt_event_id=i.event_id)))"
                if _delivery_has_receipt(db) else
                "(d.stamp=i.stamp AND (SELECT count(*) FROM bot_inbox i2 WHERE i2.scope=i.scope AND i2.stamp=i.stamp)=1)"
            )
            rows = db.execute(
                f"""SELECT sender AS sender_id, body AS content, stamp AS timestamp, event_id,
                           EXISTS (SELECT 1 FROM bot_delivery d WHERE d.scope=i.scope AND {match_expr}
                                   AND d.kind='reply' AND d.status='sent') AS assistant
                    FROM bot_inbox i WHERE scope=? AND body<>''{skip}
                    ORDER BY stamp DESC, rowid DESC LIMIT ?""",
                (self._scope(self.inbox_group or group_id), *excluded, min(100, max(1, int(limit)))),
            ).fetchall()
            late = set()
            if rows and db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_echoes'").fetchone():
                marks = ",".join("?" for _ in rows)
                late.update(x[0] for x in db.execute(
                    f"SELECT event_id FROM desktop_echoes WHERE scope=? AND event_id IN ({marks})",
                    (self._scope(self.inbox_group or group_id), *(row["event_id"] for row in rows))))
        return [dict(row, assistant=bool(row["assistant"]) or row["event_id"] in late) for row in reversed(rows)]

    def recent(self, group_id: str, limit=10) -> list[dict]:
        return self._history(group_id, limit)

    def _trace(self, group_id, event, **data):
        """只向本次调用显式传入的观察器提供跟踪数据，不写全局日志。"""
        if self.observe:
            try:
                self.observe(event, dict(group_id=group_id, **data))
            except Exception:
                # 诊断回调不参与消息处理，也不把其异常（可能带原文）写入日志。
                pass

    def _compose(self, group_id, question, *, policy, reply, event_id=None, exclude_events=(),
                 turns=None, quote_reply="", cited_message=None):
        """在读取群记录前、模型调用前及返回草稿前复核配置，避免并发换群。"""
        def require_active():
            if (not self._room(group_id) or policy != self._policy(group_id)
                    or (self.reload_config and policy != self._policy(group_id, self.reload_config()))):
                raise Blocked("group_changed")

        def trace(event, **data):
            self._trace(group_id, event, **data)

        def generate(messages):
            require_active()
            if not self.generate:
                raise ValueError("未启用生成")
            return self.generate(messages)

        self.invalidated=False
        trace("start", question=question)
        try:
            require_active()
            room = self._room(group_id)
            name = room.get("persona", self.config.get("default_persona"))
            persona = self.config.get("personas", {})[name] if name else {}
            from . import safety
            excluded = tuple(dict.fromkeys(e for e in ((event_id,) if event_id else ()) + tuple(exclude_events or ()) if e))
            with safety.guard_history() as copied_instruction:
                from . import harness
                result = harness.run(services=self.services,
                    group_id=group_id, room=room, persona=persona, question=question, reply=reply,
                    recent_rows=lambda: self._history(group_id, RECENT_LIMIT, exclude=excluded or None),
                    search=self.search, generate=generate, now=self.clock(),
                    turns=turns, profiles=self.profiles, trace=trace,
                    quote_reply=quote_reply, cited_message=cited_message,
                )
                self.check_dependencies = result.check
                text, n, r = result.text, result.evidence, result.recent
                if copied_instruction(text):
                    raise Blocked("out_of_scope")
            require_active()
            reason = safety.violation(text)
            if reason:
                raise Blocked(reason)
            result = _result("preview", group_id, text=text, evidence_count=n, recent_count=r)
        except PermissionError as exc:
            self.invalidated = (not isinstance(exc, Blocked) or str(exc)=="profile_changed")
            trace("blocked", reason=str(exc) if isinstance(exc, Blocked) else "policy")
            result = _result("blocked", group_id, reason="policy")
        except Exception as exc:
            from .tracking import failure
            self.invalidated=isinstance(exc,InvalidSource)
            trace("failed", reason=str(exc) if isinstance(exc, InvalidSource) else "generation_failed", **failure(exc))
            result = _result("failed", group_id, reason="generation_failed")
        trace("finish", status=result["status"], text=result.get("text", ""))
        return result

    def preview_reply(self, group_id: str, question: str, turns: list[dict] | None = None, *,
                      event_id=None, exclude_events=(), quote_reply="", cited_message=None) -> dict:
        """试聊。调用方按群与会话取回历史轮次，本方法不保存轮次、生成草稿或触发收发。"""
        if not self._room(group_id) or not _text(question):
            self._trace(group_id, "blocked", reason="invalid_room_or_input")
            return _result("blocked", group_id)
        return self._compose(group_id, question, policy=self._policy(group_id), reply=True, turns=turns,
                             event_id=event_id, exclude_events=exclude_events,
                             quote_reply=quote_reply, cited_message=cited_message)

    def draft(self, group_id: str, instruction: str, *, event: Incoming | None = None) -> dict:
        if not self._room(group_id) or not _text(instruction):
            return _result("blocked", group_id)
        if event and (event.group_id != group_id or event.account_id != self.account_id):
            return _result("blocked", group_id, reason="policy")
        policy = self._policy(group_id)
        preview = self._compose(group_id, instruction, policy=policy, reply=event is not None,
                                event_id=event.event_id if event else None)
        if preview["status"] != "preview":
            return preview
        text = preview["text"]
        draft_id = uuid.uuid4().hex
        expires = (event.timestamp if event else self.clock()) + self._ttl()
        if self.clock() >= expires:
            return _result("expired", group_id)
        with self._db() as db:
            db.execute("INSERT INTO bot_drafts VALUES(?,?,?,?,?)",
                       (draft_id, group_id, policy, text, expires))
        return _result("draft", group_id, text=text, draft_id=draft_id, expires=expires)

    def preview(self, draft_id: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM bot_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row or row["expires"] <= self.clock():
            return _result("blocked", "", reason="missing_or_expired")
        group_id = row["room"]
        if not self._room(group_id) or row["policy"] != self._policy(group_id):
            return _result("blocked", group_id, reason="policy")
        return _result("draft", group_id, text=row["body"], draft_id=draft_id, expires=row["expires"])

    def confirm(self, draft_id: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM bot_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            return _result("blocked", "", reason="missing_or_expired")
        return self._deliver(row["room"], row["body"], "draft", draft_id,
                             row["expires"], row["policy"])

    def owner_text(self, group_id: str, text: str, request_id: str, *, expires=None) -> dict:
        if not _text(text) or not _text(request_id):
            return _result("blocked", group_id, reason="invalid_input")
        limit = self.clock() + self._ttl()
        if expires is not None:
            if not isinstance(expires, (int, float)) or not math.isfinite(expires):
                return _result("blocked", group_id, reason="invalid_input")
            limit = min(float(expires), limit)
        return self._deliver(group_id, text, "owner", request_id, limit, self._policy(group_id))

    def poll(self, group_id: str) -> list[dict]:
        room = self._room(group_id)
        if not room:
            return [_result("blocked", group_id)]
        events = self.transport.poll(group_id, room.get("title", group_id))
        return [self.handle(e) for e in events if e.group_id == group_id]

    def handle(self, event: Incoming) -> dict:
        group_id = event.group_id
        room = self._room(group_id)
        if (not room or event.account_id != self.account_id
                or event.sender_id == self.account_id or event.live is not True
                or not all(map(_text, (event.sender_id, event.text, event.event_id)))
                or not isinstance(event.timestamp, (int, float))
                or not math.isfinite(event.timestamp)
                or not 0 <= self.clock() - event.timestamp < self._ttl()):
            return _result("ignored", group_id, reason="not_live_or_not_allowed")
        scope = self._scope(group_id)
        with self._db() as db:
            added = db.execute("INSERT OR IGNORE INTO bot_inbox VALUES(?,?,?,?,?)",
                               (scope, event.event_id, event.sender_id, event.text, event.timestamp))
            if not added.rowcount:
                return _result("duplicate", group_id)
            # 桌面上的文字无法证明是微信的定向提及。只可触发待确认草稿。
            nick = room.get("draft_on_text_mention")
            body = mention_body(event.text, nick) if _text(nick) else None
            if body and not self.transport.simulated and not self.transport.verifies_mentions:
                cooldown = max(1, int(room.get("cooldown_seconds", self.config.get("cooldown_seconds", 30))))
                claimed = db.execute(
                    """INSERT INTO bot_last_suggestion VALUES(?,?)
                       ON CONFLICT(scope) DO UPDATE SET stamp=excluded.stamp
                       WHERE stamp <= excluded.stamp - ?""", (scope, self.clock(), cooldown))
                if not claimed.rowcount:
                    return _result("cooldown", group_id)
                # 先提交去重记录，不在调用模型时持有写锁。
                db.commit()
                return self.draft(group_id, body, event=event)
        if (room.get("reply_on_mention") is not True or not self.transport.verifies_mentions
                or event.verified is not True or not isinstance(event.mention_ids, (tuple, list))
                or self.account_id not in event.mention_ids or "all" in event.mention_ids):
            return _result("stored", group_id, reason="no_verified_mention")
        policy = self._policy(group_id)
        preview = self._compose(group_id, event.text, policy=policy, reply=True, event_id=event.event_id)
        if preview["status"] != "preview":
            return preview
        return self._deliver(group_id, preview["text"], "reply", event.event_id,
                             event.timestamp + self._ttl(), policy, guard=self.check_dependencies)

    def _deliver(self, group_id, text, kind, identity, expires, policy, *, guard=None):
        room = self._room(group_id)
        if not room or policy != self._policy(group_id):
            return _result("blocked", group_id, reason="policy")
        if not self.transport.simulated and self.config.get("live_send") is not True:
            return _result("preview", group_id, text=text)
        scope, task = self._scope(group_id), _hash(kind, identity)
        source_ev = identity if kind == "reply" and isinstance(identity, str) else None
        # 独立发送互斥锁串行化发信，发信期间绝不持有 SQLite 写锁，避免阻塞入站、对账和媒体协程。
        with self._send_lock():
            # 短事务 1：核验去重、期限、配置和冷却，并先落盘 unknown 占位后立刻释放写锁。
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                now = self.clock()
                added = db.execute(
                    """INSERT OR IGNORE INTO bot_delivery(scope,task,kind,stamp,status,source_event_id)
                       VALUES(?,?,?,?,?,?)""",
                    (scope, task, kind, now, "unknown", source_ev),
                )
                if not added.rowcount:
                    prior = db.execute("SELECT status FROM bot_delivery WHERE scope=? AND task=?",
                                       (scope, task)).fetchone()
                    return _result("duplicate", group_id, previous=prior["status"])
                cooldown = max(0, int(room.get("cooldown_seconds", self.config.get("cooldown_seconds", 30))))
                early_status = None
                if now >= expires:
                    early_status = "expired"
                elif self.reload_config and policy != self._policy(group_id, self.reload_config()):
                    early_status = "blocked"
                elif kind == "reply" and db.execute(
                    """SELECT 1 FROM bot_delivery WHERE scope=? AND task<>? AND kind='reply'
                       AND status IN ('sent','simulated','unknown') AND stamp>? LIMIT 1""",
                    (scope, task, now - cooldown),
                ).fetchone():
                    early_status = "cooldown"
                if early_status is not None:
                    db.execute("UPDATE bot_delivery SET status=?, stamp=? WHERE scope=? AND task=?",
                               (early_status, self.clock(), scope, task))
                    return _result(early_status, group_id)
            # 等到发送锁以后再检查生成时依赖，不在写事务内重查档案或回执。
            if guard:
                try:
                    guard()
                except Exception:
                    with self._db() as db:
                        db.execute("UPDATE bot_delivery SET status='blocked' WHERE scope=? AND task=?", (scope,task))
                    return _result("blocked",group_id,reason="invalidated")
            # 脱离 SQLite 事务执行桌面发送。
            try:
                status = self.transport.send(group_id, room.get("title", group_id), text, expires)
                expected = "simulated" if self.transport.simulated else "sent"
                if status not in {expected, "expired", "blocked"}:
                    status = "unknown"
            except Exception:
                status = "unknown"
            # 短事务 2：写回发送回执、出站归档与精确 receipt_event_id。
            # 发送已经发生，若二次写库或回执核验异常绝不伪造回执或误报 blocked，统一落回 unknown。
            stamp = self.clock()
            receipt_ev = getattr(self.transport, "receipt", None) if status == "sent" else None
            if not isinstance(receipt_ev, str) or not receipt_ev:
                receipt_ev = None
            if status == "sent" and getattr(self.transport, "requires_receipt", False) is True and receipt_ev is None:
                status = "unknown"
            try:
                with self._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if status == "sent" and receipt_ev is not None:
                        conflict = db.execute(
                            "SELECT 1 FROM bot_delivery WHERE scope=? AND receipt_event_id=? AND task<>? LIMIT 1",
                            (scope, receipt_ev, task),
                        ).fetchone()
                        if not conflict and db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='desktop_echoes'"
                        ).fetchone():
                            conflict = db.execute(
                                "SELECT 1 FROM desktop_echoes WHERE scope=? AND event_id=? AND task<>? LIMIT 1",
                                (scope, receipt_ev, task),
                            ).fetchone()
                        if conflict:
                            status, receipt_ev = "unknown", None
                    if status == "sent" and hasattr(self.transport, "archive_sent"):
                        ok = self.transport.archive_sent(db, scope, text, stamp)
                        if ok is False:
                            status, receipt_ev = "unknown", None
                    if status == "unknown" and kind == "reply" and hasattr(self.transport, "archive_unknown"):
                        self.transport.archive_unknown(db, scope, task, text)
                    db.execute(
                        "UPDATE bot_delivery SET status=?, stamp=?, receipt_event_id=? WHERE scope=? AND task=?",
                        (status, stamp, receipt_ev, scope, task),
                    )
            except Exception:
                # 事务 1 已先落盘 status='unknown'，发信后写库失败必须返回 unknown 避免误导调用方。
                status = "unknown"
        result = _result(status, group_id)
        if status == "simulated":
            result["text"] = text
        return result
