"""群档案的只读与检索范围测试。只在临时目录构造虚构消息。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .. import ingest, sharing, storage
from ..search import index_embeddings


def _embed(texts):
    return [[0, 1] for _ in texts]


class SharingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.folder = self.home / "input"
        self.folder.mkdir()
        for gid in ("A", "B", "private"):
            self._write(gid, gid)
        with closing(storage.connect(self.home / "archive.sqlite3")) as db:
            ingest.import_directory(db, self.folder)
            self._write("A", "另一来源")
            ingest.import_directory(db, self.folder, account_id="other")
            index_embeddings(db, _embed)

    def _write(self, group, marker):
        def msg(mid, ts, text, reply=None):
            return dict(platformMessageId=mid, timestamp=ts, sender="sender", accountName="名字",
                        content=text, replyToMessageId=reply, type=0)
        doc = dict(
            chatlab={"exportedAt": 10000},
            meta=dict(groupId=group, name="同名", type="private" if group == "private" else "group"),
            members=[],
            messages=[
                msg("past", 999, "以前的活动"),
                msg("start", 1000, marker + "开始安排", "past"),
                msg("middle", 3000, marker + "路线确定", "start"),
                msg("end", 5999, marker + "最后确认", "future"),
                msg("future", 6000, "后来的活动"),
            ],
        )
        (self.folder / f"{group}.json").write_text(json.dumps(doc), encoding="utf-8")

    def lookup(self, query="安排", group="A", embed=None, **kw):
        return sharing.group_search(self.home, query, group_id=group, limit=10, embed=embed, **kw)

    def test_all_history_no_snapshot(self):
        rows = self.lookup("安排 最后确认", embed=_embed)
        self.assertEqual({r["group_id"] for r in rows}, {"A"})
        self.assertEqual({r["account_id"] for r in rows}, {"main"})
        data = json.dumps(rows, ensure_ascii=False)
        for forbidden in ("另一来源", "B开始", "private"):
            self.assertNotIn(forbidden, data)
        self.assertIn("以前的活动", data)
        self.assertIn("后来的活动", data)
        self.assertIn("B开始", self.lookup(group="B")[0]["context"])
        self.assertFalse((self.home / "published").exists())

    def test_readonly_and_live_updates(self):
        with sharing.group_archive(self.home, "A") as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM messages")
        with closing(storage.connect(self.home / "archive.sqlite3")) as writer:
            self._write("A", "周五")
            ingest.import_directory(writer, self.folder)
            self.assertIn("周五开始", self.lookup()[0]["context"])

    def test_narrow_window_excludes_references(self):
        full = self.lookup("路线")[0]
        self.assertIn("开始安排", full["context"])
        short = self.lookup("路线", since=3000, until=5999)[0]
        self.assertNotIn("开始安排", short["context"])
        self.assertIsNone(short["reply_to"])
        self.assertEqual(short["evidence_ids"], [short["id"]])
        self.assertFalse(self.lookup(since=6000, embed=_embed))
        self.assertFalse(self.lookup(until=1000))
        self.assertFalse(self.lookup(since=1000, until=1000))
        with self.assertRaises(ValueError):
            self.lookup(since=True)

    def test_empty_private_and_unknown(self):
        for bad in ("private", "", " ", None, 1):
            with self.assertRaises(PermissionError):
                self.lookup(group=bad)
        for missing in ("local-only", "A ", "同名", "A' OR 1=1"):
            self.assertEqual(self.lookup(group=missing, embed=_embed), [])
        (self.home / "archive.sqlite3").rename(self.home / "moved.db")
        self.assertFalse(self.lookup())
        self.assertFalse((self.home / "archive.sqlite3").exists())

    def test_wrong_group_reference_or_corrupted_chunk(self):
        with closing(storage.connect(self.home / "archive.sqlite3")) as db:
            with db:
                db.execute("""UPDATE messages SET message_id='only-b'
                              WHERE group_id='B' AND message_id='start'""")
                db.execute("""UPDATE messages SET reply_to='only-b'
                              WHERE group_id='A' AND message_id='middle'""")
            row = self.lookup("路线")[0]
            self.assertIsNone(row["reply_to"])
            self.assertNotIn("B开始", row["context"])
            with db:
                db.execute("""UPDATE chunks SET message_ids=json_insert(message_ids,'$[#]',
                    (SELECT id FROM messages WHERE group_id='B' LIMIT 1)) WHERE id=?""",
                    (row["chunk_id"],))
            with self.assertRaises(PermissionError):
                self.lookup("路线")
