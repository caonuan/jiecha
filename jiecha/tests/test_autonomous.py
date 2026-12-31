"""单群检索接入测试，不访问真实账号或模型。"""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from .. import autonomous, ingest, profiles, storage
from ..reasoning import InvalidSource
from ..tests.test_data import chat, msg


class BoundTools(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        src = self.home / "export"
        src.mkdir()
        docs = [
            chat("g", *(msg(str(i), f"春游提议{i}", ts=i*1000) for i in range(1, 21))),
            chat("h", msg("1", "春游越界标识")),
            chat("p", msg("1", "私人记录"), kind="private"),
        ]
        for i, doc in enumerate(docs):
            (src / f"{i}.json").write_text(json.dumps(doc))
        with closing(storage.connect(self.home / "archive.sqlite3")) as db:
            ingest.import_directory(db, src)
        self.checked = Mock()
        self.trace = Mock()
        self.generate = Mock()

    def ask(self, group="g", title="同名", window=None, exclude_event=None):
        from ..harness.types import Services
        search=Services()
        autonomous.attach(search, self.home, group, self.checked, title=title, exclude_event=exclude_event)
        search.directory()
        if group=="missing": return []
        rows=[]
        while True:
            cmd=json.loads(self.generate())
            if cmd["action"]=="finish":
                break
            hits,meta=search.step(command=cmd,question="后来的呢",now=30000,window=window,visible=set(),
                             targets=[],hint="春游第一版方案")
            rows.extend(hits)
            self.trace("search",operation=cmd["action"],count=len(hits))
        return rows

    def test_multi_round_scope_and_trace(self):
        self.generate.side_effect = [
            '{"action":"read","limit":10,"mode":"oldest"}',
            '{"action":"read","limit":10,"mode":"oldest","offset":10}',
            '{"action":"finish"}',
        ]
        rows = self.ask(window=(2000, 18000))
        self.assertEqual([r["timestamp"] for r in rows], list(range(2000, 18000, 1000)))
        calls = [c.kwargs for c in self.trace.call_args_list if c.args == ("search",)]
        self.assertEqual([(c["operation"], c["count"]) for c in calls], [("read", 10), ("read", 6)])
        self.assertNotIn("越界标识", str((self.trace.call_args_list, self.generate.call_args_list)))
        self.assertGreaterEqual(self.checked.call_count, 2)

    def test_profile_is_bound_to_group(self):
        pid = profiles.members(self.home, "g")[0]["person_id"]
        profiles.save(self.home, "h", pid, {"interests": "其他会话特征"}, 0)
        profiles.save(self.home, "g", pid, {"interests": "徒步"}, 0)
        self.generate.side_effect = [json.dumps(dict(action="profile", person=pid)), '{"action":"finish"}']
        rows = self.ask()
        self.assertEqual(rows[0]["kind"], "profile")
        self.assertIn("徒步", rows[0]["content"])
        self.assertNotIn("其他会话特征", str(rows))

    def test_mapped_reader_sees_incremental_wal(self):
        self.generate.side_effect = ['{"action":"read","mode":"latest","limit":1}',
                                     '{"action":"finish"}'] * 2
        with closing(storage.connect(self.home / "archive.sqlite3")) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            self.assertEqual(self.ask()[0]["content"], "春游提议20")
            doc = chat("g", msg("21", "改到星期日", ts=21000), exported=30000)
            (self.home / "export" / "new.json").write_text(json.dumps(doc))
            ingest.import_directory(writer, self.home / "export")
            self.assertGreater((self.home / "archive.sqlite3-wal").stat().st_size, 0)
            self.assertEqual(self.ask()[0]["content"], "改到星期日")

    def test_invalid_or_unavailable_group(self):
        self.assertEqual(self.ask("missing"), [])
        with self.assertRaises(PermissionError):
            self.ask("p")
        with self.assertRaises(InvalidSource):
            self.ask(title="另一个群名")
        self.generate.assert_not_called()

    def test_scope_and_read_only(self):
        def verify(db, **kwargs):
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM messages")
            raise InvalidSource("scope")
        self.generate.return_value='{"action":"read"}'
        with patch.object(autonomous.research, "step", side_effect=verify), self.assertRaises(InvalidSource):
            self.ask()
        self.trace.assert_not_called()
        self.assertEqual(autonomous.timeout(), 120)

    def test_deadline_applies_to_archive(self):
        self.generate.return_value='{"action":"read"}'
        with autonomous.budget(0), self.assertRaises(TimeoutError):
            self.ask(exclude_event=("g","id","副号"))

    def test_shared_deadline_is_restored(self):
        with autonomous.budget(10):
            with autonomous.budget(20):
                self.assertLessEqual(autonomous.timeout(), 10)
            with autonomous.budget(0), self.assertRaises(TimeoutError):
                autonomous.timeout()
            self.assertGreater(autonomous.timeout(), 0)
        self.assertEqual(autonomous.timeout(), 120)
