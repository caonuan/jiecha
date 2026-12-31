"""仅用虚构群和本地替身测试，绝不连接微信或真实模型。"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from ..agent import Agent
from ..transport import Incoming, MockTransport


class AgentTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "bot.sqlite"
        self.now = 10000000
        self.settings = {
            "account_id": "second",
            "default_persona": "brief",
            "personas": {
                "brief": {"name": "小助手", "style": "简短"},
                "friendly": {"name": "饭搭子", "style": "轻松", "max_chars": 35},
            },
            "groups": {
                "a": {"enabled": True, "title": "群甲",
                      "persona": "friendly", "reply_on_mention": True},
                "b": {"enabled": True, "title": "群乙"},
                "c": {"enabled": False, "title": "群丙"},
            },
        }
        self.search = Mock(return_value=[dict(group_id="a", content="主号已确认在东门")])
        self.generate = Mock(return_value="东门见！")
        self.mock = MockTransport("second")
        self.agent = self.new_agent()
        self.ev = Incoming("e1", "a", "second", "alice", "@助手 哪见？", self.now,
                           mention_ids=("second",), live=True, verified=True)

    def new_agent(self, **kwargs):
        return Agent(self.settings, self.path, search=self.search, generate=self.generate,
                     transport=self.mock, clock=lambda: self.now, **kwargs)

    def test_recent_and_group_context(self):
        self.agent.handle(replace(self.ev, text="副号看见的集合消息", event_id="e0", verified=False))
        self.agent.handle(replace(self.ev, group_id="b", text="乙群私人话题"))
        outcome = self.agent.handle(self.ev)
        self.assertEqual(outcome["status"], "simulated")
        self.assertEqual(self.mock.sent, [("a", "东门见！")])
        self.search.assert_called_once_with(self.ev.text, group_id="a", limit=5)
        system, data = self.generate.call_args.args[0]
        self.assertIn("饭搭子", system["content"])
        self.assertIn("主号已确认在东门", data["content"])
        self.assertIn("副号看见的集合消息", data["content"])
        self.assertNotIn("乙群私人话题", data["content"])
        self.assertEqual(json.loads(data["content"])["当前请求"], self.ev.text)
        self.search.reset_mock()
        self.assertEqual(self.agent.draft("b", "大家好")["status"], "draft")
        self.search.assert_not_called()
        self.assertNotIn("主号已确认", self.generate.call_args.args[0][1]["content"])

    def test_denied_never_enters_context(self):
        for ev in [
            replace(self.ev, account_id="primary"), replace(self.ev, group_id="private"),
            replace(self.ev, group_id="c"), replace(self.ev, sender_id="second"),
            replace(self.ev, live=False), replace(self.ev, timestamp=self.now - 120),
            replace(self.ev, timestamp=self.now + 1), replace(self.ev, timestamp=float("nan")),
        ]:
            self.assertEqual(self.agent.handle(ev)["status"], "ignored")
        self.assertFalse(self.agent.recent("a"))
        self.settings["paused"] = True
        self.assertEqual(self.agent.draft("a", "你好")["status"], "blocked")
        self.assertEqual(self.agent.owner_text("a", "原文", "1")["status"], "blocked")
        self.assertEqual(self.agent.handle(self.ev)["status"], "ignored")
        self.search.assert_not_called()
        self.generate.assert_not_called()

    def test_must_have_verified_direct_mention(self):
        for i, fields in enumerate([
            dict(verified=False), dict(mention_ids=()), dict(mention_ids=("all",)),
            dict(mention_ids=("all", "second")), dict(mention_ids=("other",)),
            dict(group_id="b"), dict(verified="yes"), dict(mention_ids="second"),
        ]):
            self.assertEqual(self.agent.handle(replace(
                self.ev, event_id=str(i), **fields))["status"], "stored")
        self.mock.verifies_mentions = False
        self.assertEqual(self.agent.handle(self.ev)["status"], "stored")
        self.assertFalse(self.mock.sent)
        self.search.assert_not_called()
        self.generate.assert_not_called()

    def test_disallowed_results_do_not_reach_model(self):
        self.search.return_value = [dict(group_id="b", content="泄漏")]
        self.assertEqual(self.agent.handle(self.ev)["status"], "failed")
        self.generate.assert_not_called()
        self.assertFalse(self.mock.sent)

    def test_no_command_interpretation_and_no_replay(self):
        self.generate.return_value = '{"send":"b"}'
        self.assertEqual(self.agent.handle(self.ev)["status"], "simulated")
        self.assertEqual(self.mock.sent, [("a", self.generate.return_value)])
        self.assertEqual(self.new_agent().handle(self.ev)["status"], "duplicate")
        self.assertEqual(self.new_agent().handle(replace(self.ev, event_id="e2"))["status"], "cooldown")
        self.now += 31
        self.assertEqual(self.new_agent().handle(replace(self.ev, event_id="e3"))["status"], "simulated")
        self.assertEqual(len(self.mock.sent), 2)

    def test_preview_confirm_and_expiry(self):
        draft = self.agent.draft("a", "提醒集合")
        self.assertFalse(self.mock.sent)
        self.generate.return_value = "变化的生成内容"
        self.assertEqual(self.new_agent().confirm(draft["draft_id"])["status"], "simulated")
        self.assertEqual(self.mock.sent, [("a", draft["text"])])
        self.assertEqual(self.new_agent().confirm(draft["draft_id"])["status"], "duplicate")
        second = self.agent.draft("a", "晚到五分钟")
        self.now += 121
        self.assertEqual(self.agent.confirm(second["draft_id"])["status"], "expired")
        self.assertEqual(len(self.mock.sent), 1)

    def test_expiry_during_generation(self):
        def slow(messages):
            self.now += 125
            return "回答"
        self.generate.side_effect = slow
        self.assertEqual(self.agent.handle(self.ev)["status"], "expired")
        self.assertFalse(self.mock.sent)

    def test_policy_change_and_pause(self):
        draft = self.agent.draft("a", "提醒集合")
        self.settings["groups"]["a"]["title"] = "同名变动"
        self.assertEqual(self.agent.confirm(draft["draft_id"])["status"], "blocked")
        bot = self.new_agent(reload_config=lambda: dict(self.settings, paused=True))
        self.assertEqual(bot.handle(self.ev)["status"], "blocked")
        self.assertFalse(self.mock.sent)

    def test_group_search_available_without_extra_settings(self):
        self.search.return_value = [dict(group_id="b", content="群乙约在西门")]
        result = self.agent.preview_reply("b", "约在哪里？")
        self.assertEqual(result["evidence_count"], 1)
        self.search.assert_called_once_with("约在哪里？", group_id="b", limit=5)
        self.assertIn("群乙约在西门", self.generate.call_args.args[0][-1]["content"])
        self.assertFalse(self.mock.sent)

    def test_verbatim_and_delivery_failure(self):
        text = "  整段原文\n123  "
        self.assertEqual(self.agent.owner_text("a", text, "r1")["status"], "simulated")
        self.assertEqual(self.mock.sent, [("a", text)])
        self.generate.assert_not_called()
        self.mock.send = Mock(side_effect=TimeoutError("模拟含隐私异常"))
        self.assertEqual(self.agent.owner_text("a", text, "r2"), {"status": "unknown", "group_id": "a"})
        retry = self.new_agent().owner_text("a", text, "r2")
        self.assertEqual((retry["status"], retry["previous"]), ("duplicate", "unknown"))
        self.mock.send.assert_called_once()

    def test_desktop_preview_and_target_checks(self):
        self.mock.simulated = False
        self.mock.send = Mock(return_value="sent")
        self.assertEqual(self.agent.owner_text("a", "早", "1")["status"], "preview")
        self.mock.send.assert_not_called()
        self.settings["live_send"] = True
        self.settings["groups"]["b"]["title"] = "群甲"
        self.assertEqual(self.agent.owner_text("a", "早", "1")["status"], "blocked")
        self.settings["groups"]["b"]["title"] = "群乙"
        self.assertEqual(self.agent.owner_text("a", "早", "1")["status"], "sent")
        self.mock.send.assert_called_once()

    def test_poll_whitelist(self):
        self.mock.inbox = [self.ev]
        self.assertEqual(self.agent.poll("c")[0]["status"], "blocked")
        self.assertEqual(self.mock.inbox, [self.ev])
        self.assertEqual(self.agent.poll("a")[0]["status"], "simulated")
        self.assertEqual(self.agent.poll("a"), [])

    def test_desktop_text_mention_only_suggests(self):
        self.mock.simulated = self.mock.verifies_mentions = False
        self.mock.send = Mock(return_value="sent")
        self.settings["live_send"] = True
        event = replace(self.ev, verified=False, mention_ids=())
        self.assertEqual(self.agent.handle(event)["status"], "stored")
        room = self.settings["groups"]["a"]
        room["draft_on_text_mention"] = "助手"
        for i, msg in enumerate(["引用 @助手 你好", "@助手甲 你好", "@助手", "@助手 @所有人 你好"]):
            result = self.agent.handle(replace(event, event_id=str(i), text=msg))
            self.assertEqual(result["status"], "stored")
        self.generate.assert_not_called()
        event = replace(event, event_id="new", text="@助手\u2005在哪儿？")
        reply = self.agent.handle(event)
        self.assertEqual(reply["status"], "draft")
        self.assertEqual(self.agent.preview(reply["draft_id"]), reply)
        self.assertEqual(self.agent.handle(event)["status"], "duplicate")
        self.assertEqual(self.agent.handle(replace(event, event_id="next"))["status"], "cooldown")
        self.generate.assert_called_once()
        self.search.assert_called_once_with("在哪儿？", group_id="a", limit=5)
        self.mock.send.assert_not_called()
        room["paused"] = True
        self.assertEqual(self.agent.preview(reply["draft_id"])["status"], "blocked")
        self.assertEqual(self.agent.confirm(reply["draft_id"])["status"], "blocked")
        self.mock.send.assert_not_called()

    def test_overlong_generation_aborted(self):
        self.generate.return_value = "字" * 36
        self.assertEqual(self.agent.handle(self.ev)["status"], "failed")
        self.assertFalse(self.mock.sent)
