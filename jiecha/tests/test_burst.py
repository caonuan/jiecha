"""按消息顺序回放。桌面、搜索、语义判断和模型均使用替身。"""

import tempfile
import time
import unittest
from collections import deque
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .. import burst, dialogue, feedback, listener_store as listener, live, media_query, models, tasks, topics, tracking, websearch
from ..eval.followups import results, event
from ..harness.budget import Budget


class Bursts(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.group = "local-test"
        self.target = (self.group, "临时群", "助手")
        self.sender = "display:甲"
        self.msg = "推荐几个云朵城的纸艺馆"
        self.req = dialogue.Request("a"*24, self.sender, self.msg, "提及", arrived=100)
        self.directory = SimpleNamespace(targets=lambda _: [], possibilities=lambda _: [])

    def test_queued_and_in_progress(self):
        checks = list(results())
        self.assertEqual(len(checks), 47)
        self.assertFalse([r for r in checks if not r["passed"]])

    def test_quotes_forwarding_stale_and_ambiguous(self):
        for extra in (dict(quote="先前的回复"), dict(cited=("乙", "原话")), dict(photo={}),
                      dict(single=True), dict(ambiguous=True), dict(startup_quote_at=1)):
            req = dialogue.Request("a"*24, self.sender, self.msg, "提及", **extra)
            self.assertIsNone(burst.pending(req, [(event(2, "甲", "只要东馆"), 101)]))
        for delta in (-1, 13):
            self.assertIsNone(burst.pending(self.req, [(event(2, "甲", "只要东馆"), 100+delta)]))
        self.assertTrue(burst.pending(self.req, [(event(2, "甲", "不用回复了"), 119)]).cancel)
        self.req.sender = "unknown"
        self.assertIsNone(burst.pending(self.req, [(dict(event(2, "甲", "别回了"), sender="unknown"), 101)]))

    def test_same_name_and_distinct_turns(self):
        first = event(2, "乙", "补充，查纸星城")
        queue = deque([(first, 101), (event(3, "甲", "只要东馆"), 102),
                       (event(4, "甲", "@乙 预算这个事情呢"), 102)])
        change = burst.pending(self.req, queue)
        change.apply(self.req, queue)
        self.assertEqual(self.req.parts, (self.msg, "只要东馆"))
        self.assertEqual(self.req.merged, (event(3, "甲", "")["id"],))
        self.assertEqual([pair[0]["sender"] for pair in queue], ["display:乙", self.sender])
        self.assertNotIn("纸星城", self.req.question)
        self.assertIsNone(burst.pending(self.req, queue))

    def test_ambiguous_fragment_needs_explicit_model_verdict(self):
        waiting = [(event(2, "甲", "周末得能营业"), 101)]
        draft = ("继续", "草稿")
        self.req.budget = Budget(end=time.monotonic()+12)
        self.req.guard = Mock()
        candidate = burst.pending(self.req, waiting, probe=True)
        self.assertIsNone(burst.pending(self.req, waiting))
        with patch.object(models, "complete", side_effect=["补充一个新问题", "分开", "补充"]) as model:
            for _ in range(2):
                self.assertEqual(burst.classify(self.req, candidate, draft), draft)
                self.assertIsNone(burst.pending(self.req, waiting))
            burst.classify(self.req, candidate, draft)
            self.assertEqual(burst.pending(self.req, waiting).text, ("周末得能营业",))
            self.req.changed.set()
            burst.classify(self.req, candidate, draft)
            self.assertEqual(model.call_count, 3)

    def test_after_rewrite_cancel_stops_old_draft(self):
        jobs = []
        def submit(func, req, expires):
            f = Future()
            jobs.append((f, req, expires))
            return f
        with patch.object(live.Session, "bot") as bot:
            session = live.Session(self.home, self.target, Mock(side_effect=AssertionError), Mock(submit=submit))
            session.tick([event(1, "甲", "@助手 " + self.msg)])
            f, req, deadline = jobs[0]
            b = req.budget = Budget(calls=5, public=True, submitted=True, end=time.monotonic()+33)
            session.tick([event(2, "甲", "只要东馆")])
            self.assertTrue(req.changed.is_set())
            self.assertNotIn("东馆", req.question)
            f.set_result(("继续", "第一稿"))
            session.tick([])
            second, revised, expires = jobs[1]
            self.assertIs(revised.budget, b)
            self.assertEqual((expires, b.calls, b.public), (deadline, 5, True))
            self.assertFalse(revised.changed.is_set())
            second.set_result(("继续", "第二稿"))
            session.tick([event(3, "甲", "别回了")], selected=False)
            self.assertIsNone(session.pending)
            self.assertFalse(session.memory.members)
            bot.return_value._deliver.assert_not_called()

    def test_explicit_cancel_only_same_speaker_to_this_bot(self):
        for name, text, count in (("甲", "@助手 别回了", 0), ("乙", "@助手 别回了", 1),
                                  ("甲", "@乙 别回了", 1), ("甲", "谢谢", 1)):
            with self.subTest((name, text)), patch.object(live.Session, "bot"):
                pool = Mock()
                session = live.Session(self.home, self.target, Mock(side_effect=AssertionError), pool)
                session.tick([event(1, "甲", "@助手 " + self.msg), event(2, name, text)])
                self.assertEqual(pool.submit.call_count, count)

    def test_late_supplement_expired_no_send(self):
        with patch.object(live.Session, "bot") as bot:
            session = live.Session(self.home, self.target, Mock(side_effect=AssertionError), Mock())
            f = Future()
            self.req.arrived = time.monotonic()
            session.pending = f, self.req, time.time() + 3
            f.set_result(("继续", "没有新要求的过时回复"))
            session.tick([event(3, "甲", "别联网了")])
            self.assertIsNone(session.pending)
            bot.return_value._deliver.assert_not_called()

    def test_no_new_task_from_supplements(self):
        self.req.question += "\n补充，生成一张海报"
        self.req.merged = ("b"*24,)
        with patch.object(tasks, "database", side_effect=AssertionError):
            self.assertIsNone(tasks.intake(self.home, self.group, "临时群", self.req))
        self.assertTrue(tasks.separate("任务 帮我画个海报"))

    def test_cancel_after_planning_blocks_dispatch_and_no_second_dispatch(self):
        from .. import scope, web_mcp
        config = dict(account_id="secondary", groups={self.group: dict(title="临时群")})
        self.req.budget = Budget(end=time.monotonic() + 40)
        agent = scope.scoped_agent(
            self.home, self.group, config, lambda: config, Mock(simulated=False),
            exclude_event=(self.group, self.req.event_id, "助手"), sender=self.sender,
            allow_web=True, request=self.req)
        def lookup():
            return agent.services.web_search("彩纸城 纸艺馆", news=False, timeout=10)
        with patch.object(web_mcp, "search", return_value={"results": []}) as network:
            self.req.changed.set()
            with self.assertRaises(PermissionError):
                lookup()
            network.assert_not_called()
            self.req.changed.clear()
            self.assertEqual(lookup(), {"results": []})
            with self.assertRaises(PermissionError):
                lookup()
            network.assert_called_once()

    def test_lookup_outcome_distinguishes_timeout_from_zero_hits(self):
        from .. import harness, voice
        tool_outputs = []
        web_mock = Mock(side_effect=[TimeoutError(), {"results": [], "meta": {}}])
        def run_once():
            calls = [0]
            def consult(system, messages, phase):
                calls[0] += 1
                if calls[0] == 1:
                    return '{"action":"web_search","query":"云朵城 纸艺馆"}'
                tool_outputs.append(messages[-1]["content"])
                return "这次没能完成搜索。" if "没能完成" in messages[-1]["content"] else "没查到相关纸艺馆。"
            svc = harness.Services(consult=consult, web_search=web_mock)
            return harness.run(
                group_id=self.group, room={}, persona=voice.friend(), question=self.msg,
                reply=True, recent_rows=lambda: [], generate=Mock(side_effect=AssertionError),
                now=1000000, turns=[], trace=Mock(), services=svc,
            ).text
        self.assertIn("没能完成", run_once())
        self.assertIn("没查到", run_once())
        self.assertIn("没能完成搜索", tool_outputs[0])
        self.assertIn("没有返回相关结果", tool_outputs[1])
        self.assertEqual(web_mock.call_count, 2)

    def test_no_media_recovery_or_wrong_owner(self):
        for question in ("你看到消息了吗", "上周那张图片", "昨天谁发的照片", "视频里什么声音"):
            self.assertFalse(media_query.accepts_attachment(question, "image"))
        with listener.database(self.home) as db:
            listener.bind(db, "临时群")
            state = db.execute("SELECT * FROM desktop_listener").fetchone()
            question = event(1, "甲", "@助手 这张图好笑吗")
            img = dict(event(2, "乙", "[图片]"), media="image")
            batch = []
            frame = dict(events=[question,img], gap=False, unknown=0, cursor=["a"*64,"b"*64], resumed=True)
            listener.save(db, state, frame, 101, inserted=batch, unread=2, include_media=True)
            self.assertNotIn(img, batch)
            for who in ("display:甲", "display:乙", "unknown"):
                self.assertFalse(media_query.catalog(self.home, state["gid"], 103, question["id"],
                                                     attachment=(who, img["id"], "image")))

    def test_topics_use_original_author_and_time(self):
        rows = {key: dict(id=i, timestamp=t, author=person) for i,(key,t,person) in enumerate((
            ("e1", 10, 1), ("e2", 12, 1), ("e3", 11, 2), ("e4", 8, 1), ("e5", 7, 1)), 1)}
        visible = {key: {"原文": text} for key,text in [
            ("e2", "秋季长跑改到东门"), ("e3", "我准备去秋季长跑"),
            ("e4", "听说秋季长跑改天了"), ("e5", "准备去看书展"), ("e1", "秋季长跑计划在南门")]}
        self.assertEqual(topics.sequences("秋季长跑最终在哪", rows, visible), [("e1", "e2")])
        rows["e1"]["pending"] = True
        self.assertFalse(topics.sequences("秋季长跑最终在哪", rows, visible))

    def test_feedback_contains_no_original_data(self):
        with tracking.Trace(self.home, self.group, "desktop", "私有正文", request=self.req) as trace:
            trace.step("web", dict(status="unavailable", message="秘密正文"))
            trace.step("model", dict(finish="length"))
            trace.step("web", dict(status="私人标签"))
        tracking.record_delivery(self.home, trace.id, "unknown", None, elapsed=0)
        counts = feedback.summary(self.home, 0)
        self.assertEqual(len(counts), 3)
        self.assertNotIn("私", str(counts))
        self.assertNotIn("秘密", str(counts))
