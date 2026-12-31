"""虚构群的跨批次续段、双向引用、话题时间线与失效恢复。"""

import json
import tempfile
import unittest
from pathlib import Path

from .. import ingest, research, search, storage, topics
from .test_data import chat, msg


class Evidence(unittest.TestCase):
    def setUp(self):
        self.src = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = storage.connect(self.src / "archive.sqlite3")
        self.addCleanup(self.db.close)
        rows = [
            msg("q", "周六去打球吗？", ts=100),
            msg("other", "发照片给我", sender="p", name="纸月", ts=101),
            msg("yes", "可以", sender="b", name="蓝桐", reply="q", ts=3100),
            msg("no", "临时有事，去不了", sender="b", name="蓝桐", ts=3120),
            msg("future", "不去了，改期", sender="b", name="蓝桐", reply="q", ts=6000),
        ]
        for g, doc in enumerate(
            (chat("g", *rows), chat("outside", msg("q", "周六去打球吗？"), msg("no", "越界", reply="q")))
        ):
            (self.src / f"{g}.json").write_text(json.dumps(doc))
        ingest.import_directory(self.db, self.src)
        self.ids = dict(self.db.execute("SELECT message_id,id FROM messages WHERE group_id='g'"))

    def lookup(self, query, **args):
        return search.search_room(
            self.db, query, group_id="g", limit=5, embed=None, dialogue=True, now=4000, **args
        )

    def test_unindexed_stages_respect_source_author_and_window(self):
        self.db.execute("UPDATE messages SET content='今天试驾' WHERE message_id='q'")
        self.db.execute("UPDATE messages SET content='已经提车' WHERE message_id IN ('yes','future')")
        sections = topics.timeline(self.db, "g", "选车", since=100, until=6000)
        self.assertEqual(dict(sections), {self.ids["q"]: "商议", self.ids["yes"]: "进展"})
        self.assertFalse(topics.timeline(self.db, "g", "选车", since=101, until=6000, sender="a"))
        self.assertEqual(dict(topics.timeline(self.db, "g", "选车", since=101, until=6000, sender="b")),
                         {self.ids["yes"]: "进展"})

    def test_same_platform_id_in_two_sources_cannot_move_a_reply(self):
        rows, _ = research.step(self.db, group_id="g", secondary="outside", question="回复",
                                now=4000, command=dict(action="read"), visible=set())
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id[self.ids["yes"]]["reply_id"], self.ids["q"])
        self.assertNotEqual(next(r for r in rows if r["content"] == "越界")["reply_id"], self.ids["q"])

    def test_forward_reverse_and_correction(self):
        hit = self.lookup("打球")[0]
        self.assertEqual(hit["links"][self.ids["yes"]], self.ids["q"])
        self.assertIn("临时有事", hit["context"])
        self.assertNotIn("改期", hit["context"])
        self.assertNotIn("越界", hit["context"])
        back = self.lookup("可以", sender_id="b")[0]
        self.assertEqual(back["message_id"], "yes")
        self.assertIn("周六去打球", back["context"])
        self.assertNotIn("照片", back["context"])

    def test_time_edge_and_no_echo(self):
        hit = self.lookup("可以", since=3100, until=3110)[0]
        self.assertEqual(hit["evidence_ids"], [self.ids["yes"]])
        self.assertNotIn("周六", hit["context"])
        self.assertNotIn("临时", hit["context"])
        hide = lambda ids: set(ids) & {self.ids["yes"]}
        result = self.lookup("可以", non_evidence=hide)
        self.assertEqual(result[0]["id"], self.ids["no"])
        self.assertNotIn("可以", result[0]["context"])
        self.assertNotIn("可以", self.lookup("打球", non_evidence=hide)[0]["context"])

    def test_combined_evidence_no_duplicates(self):
        batches=[research.step(self.db,group_id="g",question="打球",now=4000,
                   command=dict(action="search",query=q),visible=set())[0] for q in ("打球","可以")]
        rows=research._combine(batches)
        ids = [i for row in rows for i in row["evidence_ids"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn(self.ids["yes"], ids)
        self.assertIn(self.ids["no"], ids)
        self.assertTrue(any(r.get("reply_label") for r in rows))
