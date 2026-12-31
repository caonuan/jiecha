"""仅跟踪本应用的群内请求。按群分区，短期保留输入、可见输出和证据。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar

from . import safety, settings, sqlite_util

active = ContextVar("wechat_trace", default=None)
KINDS = ("chat", "profile", "desktop", "search")
FIELDS = "id,kind,stamp,question,status,elapsed,model,input_tokens,output_tokens,hits,calls,thread"
_THINK_TAG = re.compile(r"</?(?:think|analysis|thinking)\b", re.I)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL, kind TEXT NOT NULL, stamp INTEGER NOT NULL,
  thread TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
  elapsed INTEGER, model TEXT, input_tokens INTEGER, output_tokens INTEGER, hits INTEGER DEFAULT 0,
  calls INTEGER DEFAULT 0, answer TEXT, steps TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS desktop_replies(
  run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
  sender TEXT, trigger TEXT, delivery TEXT NOT NULL, delivery_stamp INTEGER, sent_text TEXT
);
CREATE TABLE IF NOT EXISTS attempts(
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    scope TEXT NOT NULL, task TEXT NOT NULL, source TEXT NOT NULL, attempted TEXT, submitted INTEGER
);
CREATE TABLE IF NOT EXISTS trace_meta(
    k TEXT PRIMARY KEY, v REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS run_group ON runs(group_id,stamp DESC);
CREATE INDEX IF NOT EXISTS run_thread ON runs(group_id,thread,stamp);
CREATE INDEX IF NOT EXISTS run_stamp ON runs(stamp);
"""


@contextmanager
def db(home):
    conn = sqlite_util.open_db(
        home / "traces.sqlite3", timeout=8, busy_ms=8000, foreign_keys=True,
        schema=_SCHEMA, schema_tag="traces", check_table="trace_meta",
    )
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def _ro_db(home):
    """只读查询专用，不执行 WAL 切换或建表 DDL，避免高频轮询触发写锁冲突。"""
    conn = sqlite_util.open_db(
        home / "traces.sqlite3", readonly=True, timeout=5, busy_ms=5000, check_table="runs",
    )
    if conn is None:
        yield None
        return
    try:
        yield conn
    finally:
        conn.close()


def _ms(t):
    return round((time.monotonic() - t) * 1000)


def failure(exc):
    import traceback
    frames = traceback.extract_tb(exc.__traceback__)
    return dict(error_type=type(exc).__name__, stage=frames[-1].name if frames else "unknown",
                frames=[f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in frames[-6:]])


def attempted(home, run_id, text):
    with db(home) as conn:
        conn.execute("UPDATE attempts SET attempted=?,submitted=? WHERE run_id=?",
                     (safety.redact(text), int(time.time()), run_id))


def recover(home):
    """监听器持有单实例锁时执行。只补充状态，绝不重新排队。"""
    from . import inbox
    with inbox._open(home) as (queue, state), db(home) as conn:
        if not state:
            return 0
        pending = conn.execute("""SELECT a.* FROM attempts a JOIN desktop_replies d USING(run_id)
                                 WHERE d.delivery='pending'""").fetchall()
        for r in pending:
            status, stamp = "expired", int(time.time())
            proof = queue.execute("SELECT status,stamp FROM bot_delivery WHERE scope=? AND task=?",
                                  (r["scope"], r["task"])).fetchone() if r["submitted"] else None
            if proof:
                status, stamp = proof
            run = conn.execute("SELECT steps,elapsed FROM runs WHERE id=?", (r["run_id"],)).fetchone()
            steps = json.loads(run["steps"])
            detail = dict(status=status, recovered=True, event_id=r["source"])
            if status == "unknown":
                detail["_check"] = [r["scope"],r["task"]]
            steps.append(dict(event="delivery",ms=run["elapsed"] or 0,data=safety.clean(detail)))
            conn.execute("UPDATE desktop_replies SET delivery=?,delivery_stamp=?,sent_text=? WHERE run_id=?",
                         (status, int(stamp), safety.redact(r["attempted"]) if status == "sent" else None, r["run_id"]))
            conn.execute("""UPDATE runs SET status=CASE WHEN status='running' THEN 'interrupted' ELSE status END,
                            steps=? WHERE id=?""", (json.dumps(steps,ensure_ascii=False), r["run_id"]))
        return len(pending)


def record_delivery(home, run_id, status, sent, *, elapsed=None, local=None, event=None, details=None):
    # 模型调用已结束，只有桌面端返回确认后才能标为已发送。
    with db(home) as conn:
        conn.execute("""UPDATE desktop_replies SET delivery=?,delivery_stamp=?,sent_text=?
                        WHERE run_id=? AND delivery='pending'""",
                     (status, int(time.time()), safety.redact(sent) if status == "sent" else None, run_id))
        if elapsed is not None and conn.execute("SELECT changes()").fetchone()[0]:
            from . import agent, feedback, inbox
            row = conn.execute("SELECT elapsed,steps FROM runs WHERE id=?", (run_id,)).fetchone()
            steps = json.loads(row["steps"])
            data = safety.clean(dict(status=status, duration=elapsed, **(details or {})))
            if status == "unknown" and local and event:
                data["_check"] = [inbox._scope(local), agent._hash("reply", event)]
            steps.append(dict(event="delivery", ms=(row["elapsed"] or 0)+elapsed, data=data))
            data["replay"] = feedback.tags(steps, status)
            conn.execute("UPDATE runs SET steps=? WHERE id=?", (json.dumps(steps, ensure_ascii=False), run_id))


class Trace:
    def __init__(self, home, group, kind, question, thread="", *, request=None):
        if not group or kind not in KINDS:
            raise ValueError
        self.home, self.group, self.kind = home, group, kind
        self.id, self.steps = uuid.uuid4().hex, []
        self.model = self.inputs = self.outputs = None
        self.calls = self.hits = 0
        self.started = time.monotonic()
        self.answer, self.status = "", "ok"
        now = int(time.time())
        with db(home) as conn:
            # 跨进程共享的 10 分钟清理水位（避免管理端短生命周期子进程每次请求都跑 DELETE 写事务）。
            row = conn.execute("SELECT v FROM trace_meta WHERE k='last_prune'").fetchone()
            last_prune = float(row[0]) if row else 0.0
            if now - last_prune >= 600:
                conn.execute("DELETE FROM runs WHERE stamp<?", (now - 30 * 86400,))
                conn.execute("INSERT OR REPLACE INTO trace_meta(k,v) VALUES('last_prune',?)", (float(now),))
            conn.execute("""INSERT INTO runs(id,group_id,kind,stamp,thread,question)
                            VALUES(?,?,?,?,?,?)""", (self.id, group, kind, now, thread, safety.redact(question)))

            if request is not None:
                if kind != "desktop":
                    raise ValueError
                request.trace_id = self.id
                if request.local:
                    from . import agent, inbox
                    conn.execute("INSERT INTO attempts(run_id,scope,task,source) VALUES(?,?,?,?)",
                                 (self.id, inbox._scope(request.local), agent._hash("reply", request.event_id),
                                  request.event_id))
                    self.step("chain", dict(event_id=request.event_id, previous=request.parent,
                              author=request.cited[0] if request.cited else "助手" if request.quote else "",
                              quote=request.cited[1] if request.cited else request.quote,
                              merged=request.merged, revised=request.revised))
                sender = request.sender.removeprefix("display:") if request.sender.startswith("display:") else None
                conn.execute("""INSERT INTO desktop_replies(run_id,sender,trigger,delivery)
                                VALUES(?,?,?,'pending')""", (self.id, safety.redact(sender), request.trigger))

    def __enter__(self):
        self.token = active.set(self)
        return self

    def __exit__(self, exc, value, tb):
        active.reset(self.token)
        if exc:
            self.status = "blocked" if issubclass(exc, PermissionError) else "failed"
            self.step("error", dict(reason=exc.__name__, **failure(value)))
        self._flush(self.status)

    def _flush(self, status):
        answer = self.answer
        if isinstance(answer, str) and _THINK_TAG.search(answer):
            from .models import visible
            answer = visible(answer)
            if _THINK_TAG.search(answer):
                answer = ""
        with db(self.home) as conn:
            conn.execute("""UPDATE runs SET status=?, elapsed=?,model=?,input_tokens=?,output_tokens=?,
                         hits=?,calls=?,answer=?,steps=? WHERE group_id=? AND id=?""",
                         (status, _ms(self.started), self.model, self.inputs, self.outputs, self.hits,
                          self.calls, safety.redact(answer), json.dumps(self.steps, ensure_ascii=False), self.group, self.id))

    def step(self, event, data):
        if data.get("group_id", self.group) != self.group:
            raise PermissionError
        if event == "search":
            self.hits += len(data["rows"])
        if event == "finish":
            self.answer = data.get("text", "")
            if data.get("status") in ("failed", "blocked"):
                self.status = data["status"]
        if event not in ("start", "finish"):
            self.steps.append({"event": event, "ms": _ms(self.started), "data": safety.clean(data)})

    def record(self, route, payload, result, started, failure):
        """只取模型请求体中的业务字段，不收集 HTTP 头、向量、密钥和思维链。"""
        usage = result.get("usage") or {}
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        self.calls += 1
        if prompt is not None:
            self.inputs = (self.inputs or 0) + int(prompt)
        elif isinstance(payload, dict) and (failure is None or result):
            # 上游省略 usage 时按保守字符长度估算输入 token，防止绕过单轮预算上限。
            if route == "chat/completions":
                chars = sum(len(str(m.get("content", ""))) for m in payload.get("messages", ()) if isinstance(m, dict))
                self.inputs = (self.inputs or 0) + max(1, chars // 2)
            elif route == "embeddings":
                chars = sum(len(str(t)) for t in payload.get("input", ()))
                self.inputs = (self.inputs or 0) + max(1, chars // 2)
        if completion is not None:
            self.outputs = (self.outputs or 0) + int(completion)
        model = payload["model"] if settings.TRACE_MODEL_TEXT else "local"
        meta = dict(model=model, duration=_ms(started), prompt=prompt, completion=completion, error=failure)
        if route == "embeddings":
            self.model = self.model or model
            self.step("embedding", dict(meta, query=payload["input"]) if settings.TRACE_MODEL_TEXT else meta)
        else:
            self.model = model
            choice = (result.get("choices") or [{}])[0]
            content = (choice.get("message") or {}).get("content") or ""
            from .models import visible
            content = visible(content)
            if _THINK_TAG.search(content):
                content = ""
            if settings.TRACE_MODEL_TEXT:
                meta.update(messages=payload["messages"], output=content.strip())
            self.step("model", dict(meta, finish=choice.get("finish_reason"), temperature=payload.get("temperature")))
        self._flush("running")


def history(home, group, thread, limit=12, *, aliases=()):
    groups = (group, *aliases)
    marks = ",".join("?" for _ in groups)
    with _ro_db(home) as conn:
        if conn is None:
            return []
        rows = conn.execute(f"""SELECT {FIELDS},answer FROM runs WHERE group_id IN ({marks}) AND thread=?
            AND kind='chat' AND status='ok' ORDER BY stamp DESC,rowid DESC LIMIT ?""",
            (*groups, thread, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def turns(home, group, thread, *, aliases=()):
    return [dict(group_id=group, role=role, content=row[key])
            for row in history(home, group, thread, 6, aliases=aliases)
            for role, key in (("user", "question"), ("assistant", "answer"))]


def _status(row):
    result = dict(row)
    if result["status"] == "running" and result["stamp"] < time.time() - 180:
        result["status"] = "interrupted"
    if result.get("delivery") == "pending" and result["stamp"] < time.time() - 180:
        result["delivery"] = "unknown"
    return result


_EXTRA = "group_id,sender,trigger,delivery,delivery_stamp,sent_text"
_JOIN = "runs LEFT JOIN desktop_replies ON run_id=id"


def _confirmed_late(home, check):
    from . import inbox
    if not check:
        return False
    with inbox._open(home) as (conn, state):
        if not state or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_echoes'").fetchone():
            return False
        return bool(conn.execute("SELECT 1 FROM desktop_echoes WHERE scope=? AND task=? AND event_id IS NOT NULL",
                                 check).fetchone())


def _delivery_check(steps):
    for step in reversed(steps):
        if step.get("event") == "delivery":
            data = step.get("data")
            if isinstance(data, dict) and "_check" in data:
                return data
    return None


def listing(home, groups, kind, page):
    if not groups or kind and kind not in (*KINDS, "sent", "security"):
        raise ValueError
    scope = "group_id IN (" + ",".join("?" for _ in groups) + ")"
    where = scope
    params = tuple(groups)
    if kind == "sent":
        where += " AND delivery='sent'"
    elif kind == "security":
        where += """ AND (status='blocked' OR delivery='blocked'
                    OR EXISTS (SELECT 1 FROM json_each(runs.steps) j
                               WHERE json_extract(j.value,'$.event')='security'))"""
    elif kind:
        where += " AND kind=?"
        params += (kind,)
    with _ro_db(home) as conn:
        if conn is None:
            return dict(total=0, sent=0, items=[])
        sent = conn.execute(f"SELECT count(*) FROM {_JOIN} WHERE {scope} AND delivery='sent'", tuple(groups)).fetchone()[0]
        total = conn.execute(f"SELECT count(*) FROM {_JOIN} WHERE {where}", params).fetchone()[0]
        rows = conn.execute(f"""SELECT {FIELDS},{_EXTRA},
                           CASE WHEN delivery='unknown' THEN steps END AS raw_steps
                           FROM {_JOIN} WHERE {where}
                    ORDER BY stamp DESC,runs.rowid DESC LIMIT 20 OFFSET ?""", (*params, page*20)).fetchall()
    items = [_status(row) for row in rows]
    checks = []
    for item in items:
        raw_steps = item.pop("raw_steps", None)
        if raw_steps:
            delivery = _delivery_check(json.loads(raw_steps))
            if delivery and delivery.get("_check"):
                checks.append((item, tuple(delivery["_check"])))
    if checks:
        from . import inbox
        with inbox._open(home) as (sconn, state):
            has_echoes = bool(
                state and sconn.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_echoes'").fetchone()
            )
            for item, chk in checks:
                if has_echoes and len(chk) == 2:
                    item["late_echo"] = bool(
                        sconn.execute(
                            "SELECT 1 FROM desktop_echoes WHERE scope=? AND task=? AND event_id IS NOT NULL",
                            chk,
                        ).fetchone()
                    )
                else:
                    item["late_echo"] = False
    return dict(total=total, sent=sent, items=items)


def detail(home, group, trace_id, *, aliases=()):
    allowed = (group, *aliases)
    scope = ",".join("?" for _ in allowed)
    with _ro_db(home) as conn:
        if conn is None:
            raise PermissionError
        row = conn.execute(f"""SELECT {FIELDS},{_EXTRA},answer,steps FROM {_JOIN}
                           WHERE group_id IN ({scope}) AND id=?""", (*allowed, trace_id)).fetchone()
        if row is None:
            raise PermissionError
        steps = json.loads(row["steps"])
        attempt_text = None
        delivery = _delivery_check(steps)
        # 无论是否位于末尾，均剥离全部内部 _check 标记。
        for step in steps:
            if step.get("event") == "delivery" and isinstance(step.get("data"), dict) and step["data"] is not delivery:
                step["data"].pop("_check", None)
        if delivery is not None:
            check = delivery.pop("_check", None)
            if check:
                delivery["late_echo"] = _confirmed_late(home, check)
                if delivery["late_echo"]:
                    attempt = conn.execute("SELECT attempted FROM attempts WHERE run_id=?", (trace_id,)).fetchone()
                    if attempt:
                        attempt_text = attempt[0]
                result = dict(_status(row), steps=steps, late_echo=delivery["late_echo"])
                if attempt_text is not None:
                    result["sent_text"] = safety.redact(attempt_text)
                return result
    return dict(_status(row), steps=steps)
