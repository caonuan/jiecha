"""用虚构群聊验证指代、人物索引和复核的权限边界。"""
import unittest
from unittest.mock import Mock

from .. import (appellations, continuity, dialogue)


class ConversationTests(unittest.TestCase):
    def test_anchored_quote_branch_stops_before_other_topics(self):
        d = dialogue.Dialogue("group")
        sender = "display:纸月"
        for i in range(7):
            event = dict(id=str(i), sender=sender, body=f"问题{i}")
            req = d.plan(event, i*20, event["body"], None if i == 0 else f"回答{i-1}")
            d.finish(req, "继续", f"回答{i}", i*20)
        req = d.plan(event, 150, None, "回答4")
        self.assertEqual(req.history, (("问题4", "回答4"),))
        turns = req.turns("group")
        self.assertEqual(len(turns), 10)
        self.assertEqual(turns[0]["content"], "问题0")
        self.assertNotIn("问题5", str(turns))
        self.assertFalse(d.plan(dict(event, sender="display:路人"), 150, None, "回答4").turns("group"))
        self.assertFalse(d.plan(event, 900, None, "回答4").turns("group"))

    def test_chain_discards_ambiguous_and_unrelated_replies(self):
        turns = [dict(role=k, content=c) for c in ("出发", "签到")
                 for k,c in (("user",c), ("assistant","收到"))]
        self.assertFalse(continuity.branch(turns, "收到"))
        self.assertFalse(continuity.branch(turns, "未出现"))
        self.assertFalse(continuity.root(["问题"], True))
        self.assertFalse(continuity.root(["问题"], -1))
        self.assertFalse(continuity.root(["问题"], 2))
        self.assertEqual(continuity.root(["问题"], 1), "问题")

    def test_period_is_a_subset_of_single_day(self):
        self.assertEqual(continuity.interval((0,86400), "晚上"), (64800,86400))
        self.assertEqual(continuity.interval((0,172800), "晚上"), (0,172800))
        self.assertEqual(continuity.interval((0,86400), {}), (0,86400))
        self.assertIsNone(continuity.interval(None, "下午"))

    def test_short_names_are_only_candidates(self):
        idx = appellations.Index({"a":["灯"], "b":["灯的助手"], "c":["72"]})
        text = "灯前晚忙吗"
        self.assertFalse(list(idx.spans(text)))
        self.assertEqual(list(idx.spans(text, potential=True))[0][-1], "a")
        self.assertEqual(idx.replace(text, {"a":"小灯"}), text)
        self.assertEqual([x[3] for x in idx.spans("灯的助手前晚忙吗", potential=True)], ["b"])
        self.assertFalse(list(idx.spans("72个苹果", potential=True)))
        self.assertFalse(list(idx.spans("https://example.org/灯", potential=True)))

    def test_no_editor_injected_sentences(self):
        from ..harness.protocol import parse, TERMINAL
        with self.assertRaises(ValueError):
            parse('{"action":"answer","keep":[2,0]}',TERMINAL)

    def test_research_keeps_final_answer_budget(self):
        from ..harness.budget import Budget
        b=Budget()
        self.assertTrue(b.available())
        for spent in (Budget(calls=18),Budget(inputs=60000),Budget(tools=3),Budget(decisions=5)):
            self.assertFalse(spent.available())

    def test_only_the_identified_members_own_card_is_preserved(self):
        idx=appellations.Index({"a":["老星","小星","星星"],"b":["班长","大海"]})
        labels={"a":"星星","b":"大海"}
        phrase="老星在群里显示为小星，和班长不是同一个人"
        text=idx.replace(phrase,labels,preserve=("小星","a"))
        self.assertEqual(text,"星星在群里显示为小星，和大海不是同一个人")
        self.assertNotIn("小星",idx.replace(phrase,labels,preserve=("小星","b")))
