"""仅使用虚构数据，临时库，不访问任何模型或设备。"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ..ingest import import_directory
from ..search import index_embeddings, search
from ..settings import SAMPLE_MEMBER
from ..storage import connect


def msg(mid, content, *, sender="a", name=SAMPLE_MEMBER, reply=None, ts=100, nick=""):
    return dict(platformMessageId=mid, content=content, timestamp=ts, sender=sender,
                type=0, accountName=name, groupNickname=nick, replyToMessageId=reply)


def chat(group_id, *rows, exported=1000, kind="group", members=None):
    return dict(chatlab=dict(version="0.0.2", exportedAt=exported),
                meta=dict(type=kind, groupId=group_id, name="同名", platform="wechat"),
                members=members or [], messages=rows)


def embed(texts):
    return [[1.0, 0.0] if "聚餐" in s or "饭局" in s else [0.0, 1.0] for s in texts]


class DataTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "export"
        self.folder.mkdir()
        self.conn = connect(Path(tmp.name) / "archive.sqlite3")
        self.addCleanup(self.conn.close)

    def write(self, doc, path="chat.json"):
        file = self.folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def ingest(self, account="main"):
        return import_directory(self.conn, self.folder, account_id=account)

    def one(self, query):
        return self.conn.execute(query).fetchone()[0]

    def test_recent_ranking_and_explicit_history(self):
        from ..search import prefer_recent, recency_weight, search_room
        now = 800 * 86400
        self.write(chat("g", msg("old", "聚餐聚餐聚餐", ts=100),
                        msg("new", "聚餐改到北门", ts=now-3600),
                        msg("future", "聚餐预告", ts=now+1800), exported=now+2000))
        self.ingest()
        recent = search(self.conn, "聚餐", group_id="g", now=now, limit=1)
        self.assertEqual(recent[0]["message_id"], "new")
        self.assertGreater(recent[0]["recency_weight"], 1.8)
        for kwargs in (dict(since=0), dict(until=now), dict(recent=False)):
            hits = search(self.conn, "聚餐", group_id="g", now=now, **kwargs)
            self.assertEqual([h["message_id"] for h in hits], ["old", "new"])
            self.assertNotIn("recency_weight", hits[0])
        self.assertEqual(recency_weight(now, now), 1.85)
        self.assertGreater(recency_weight(now, now-86400), recency_weight(now, now-30*86400))
        self.assertAlmostEqual(recency_weight(now, 0), 1, places=6)
        for question in ("当年聚餐怎么说的", "最早的安排", "这几年有哪些变化", "2023年到现在"):
            self.assertFalse(prefer_recent(question))
        self.assertTrue(prefer_recent("现在呢"))
        self.write(chat("secondary", msg("live", "聚餐今天改期", ts=now), exported=now+1), "other.json")
        self.ingest()
        hits = search_room(self.conn, "聚餐", group_id="g", secondary="secondary",
                           now=now, limit=2, embed=None)
        self.assertEqual([h["message_id"] for h in hits], ["live", "new"])

    def test_recent_weak_semantic_match_does_not_displace_relevant_history(self):
        now = 500 * 86400
        self.write(chat("g", msg("a", "聚餐原计划", ts=100),
                        msg("b", "无关天气", ts=now-30), exported=now))
        self.ingest()
        def vectors(texts):
            return [[0.1, 0.995] if "天气" in t else [1., 0.] for t in texts]
        index_embeddings(self.conn, vectors)
        hits = search(self.conn, "饭局", group_id="g", now=now, embed=vectors)
        self.assertEqual([h["message_id"] for h in hits], ["a", "b"])
        self.assertGreater(hits[0]["score"], hits[1]["score"])

    def test_repeat_and_identity(self):
        self.write(chat("g", msg("010", "收到", nick="小舟"), msg("011", "收到"),
                        msg("012", None, sender="UNKNOWN"), msg("013", "", sender="SYSTEM")))
        self.write(chat("z", msg("010", "收到", sender="b"), msg("011", "收到")), "z.json")
        first = self.ingest()
        self.assertEqual(first["people"], 2)
        self.assertEqual(first["inserted"], 6)
        self.assertEqual(self.ingest()["skipped_files"], 2)
        self.assertEqual(self.ingest()["inserted"], 0)
        self.assertEqual(self.one("SELECT count(*) FROM groups"), 2)
        self.assertEqual(self.one("SELECT count(*) FROM members"), 3)
        self.assertEqual(self.one("SELECT count(*) FROM messages WHERE message_id='010'"), 2)
        self.assertEqual(self.one("SELECT count(*) FROM aliases WHERE name='小舟'"), 1)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_rollback_and_manifest(self):
        self.write(chat("g", msg("m", "历史记录")))
        self.write(dict(formats={}, account_id="owner1", conversation_id="g"), ".manifest.json")
        self.ingest()
        self.write(chat("g", msg("m", "新版本"), exported=2000))
        self.write(chat("z", msg("a", "重复"), msg("a", "重复")), "z.json")
        with self.assertRaises(ValueError):
            self.ingest()
        self.assertEqual(self.one("SELECT content FROM messages"), "历史记录")
        (self.folder / "z.json").unlink()
        self.write(dict(formats={}, account_id="owner2", conversation_id="g"), ".manifest.json")
        with self.assertRaises(ValueError):
            self.ingest()
        self.assertEqual(self.one("SELECT content FROM messages"), "历史记录")

    def test_watermark_and_partial_backfill(self):
        original = msg("1", "原文")
        self.write(chat("g", original, msg("2", "后文"), exported=1000))
        self.ingest()
        self.write(chat("g", original, exported=3000))
        self.assertEqual(self.ingest()["updated"], 0)
        self.write(chat("g", msg("1", "已过时"), msg("2", "修订"), msg("3", "补录", ts=10),
                        exported=2000))
        result = self.ingest()
        self.assertEqual((result["updated"], result["inserted"]), (1, 1))
        self.assertEqual(self.one("SELECT content FROM messages WHERE message_id='1'"), "原文")
        self.assertEqual(self.one("SELECT content FROM messages WHERE message_id='2'"), "修订")
        self.write(chat("g", original, msg("2", "修订"), msg("3", "补录", ts=10), exported=4000))
        self.ingest()
        self.assertEqual(self.one("SELECT min(observed_at) FROM messages"), 4000)
        self.write(chat("g", msg("2", "重命名", name="新名字"), exported=5000))
        self.ingest()
        self.assertEqual(self.one("SELECT count(*) FROM aliases WHERE sender_id='a'"), 2)
        self.assertEqual(self.one("SELECT min(first_seen) FROM aliases WHERE name='新名字'"), 5000)

    def test_scope_and_reference(self):
        self.write(chat("g", msg("a", "纸星台", ts=1), msg("b", "上次聚餐", reply="a", ts=1000)))
        self.write(chat("z", msg("a", "机密信息"), msg("b", "上次聚餐")), "z.json")
        self.write(chat("dm", msg("a", "私聊聚餐"), kind="private"), "p.json")
        self.ingest()
        self.ingest("other")
        index_embeddings(self.conn, embed)
        results = search(self.conn, "聚餐", group_id="g")
        self.assertEqual(len(results), 1)
        hit = results[0]
        self.assertEqual((hit["account_id"], hit["group_id"], hit["message_id"]), ("main", "g", "b"))
        self.assertIn("纸星台", hit["context"])
        self.assertNotIn("机密", hit["context"])
        self.assertNotIn("纸星台", search(self.conn, "聚餐", group_id="g", since=2)[0]["context"])
        self.assertFalse(search(self.conn, "聚餐", group_id="g", until=1000))
        self.assertFalse(search(self.conn, "聚餐", group_id="dm", embed=embed))
        self.assertFalse(search(self.conn, "聚餐", group_id="g", sender_id="b"))
        with self.assertRaises(ValueError):
            search(self.conn, "聚餐", group_id="")
        self.assertEqual(len(search(self.conn, "聚餐")), 3)
        self.assertTrue(search(self.conn, "纸"))
        self.assertEqual(search(self.conn, "饭局", group_id="g"), [])
        self.assertEqual(search(self.conn, "饭局", group_id="g", embed=embed)[0]["message_id"], "b")

    def test_private_missing_id(self):
        self.write(chat(None, msg("1", "隐私"), kind="private"))
        with self.assertRaises(ValueError):
            self.ingest()
        self.write(dict(formats={}, account_id="main", conversation_id="contact"), ".meta.json")
        self.assertEqual(self.ingest()["inserted"], 1)
        self.assertEqual(self.one("SELECT group_id FROM messages"), "contact")
        self.write(chat(None, msg("2", "另一位"), kind="private"), "other.json")
        with self.assertRaises(ValueError):
            self.ingest()

    def test_wrong_manifest_even_when_hash_is_known(self):
        self.write(chat("abc@chatroom", msg("1", "群消息")))
        self.ingest()
        self.write(dict(formats={}, account_id="main", conversation_id="xyz"), ".meta.json")
        with self.assertRaises(ValueError):
            self.ingest()
        self.write(chat(None, msg("2", "私聊"), kind="private"))
        self.write(dict(formats={}, account_id="main", conversation_id="abc@chatroom"), ".meta.json")
        with self.assertRaises(ValueError):
            self.ingest()
        self.assertFalse(search(self.conn, "私聊", group_id="abc@chatroom"))

    def test_parallel_reader_and_embedding(self):
        self.write(chat("g", msg("1", "原始记录")))
        self.ingest()
        archive = self.folder.parent / "archive.sqlite3"
        self.conn.execute("UPDATE messages SET content='尚未提交'")
        reader = connect(archive)
        self.addCleanup(reader.close)
        self.assertEqual(search(reader, "原始记录")[0]["content"], "原始记录")
        self.assertFalse(reader.in_transaction)
        self.conn.rollback()

        def reimport(texts):
            self.write(chat("g", msg("1", "变更记录"), exported=2000))
            self.ingest()
            return embed(texts)

        result = index_embeddings(reader, reimport)
        self.assertEqual(result["indexed"], 0)
        self.assertEqual(result["remaining"], 1)
        self.assertEqual(search(reader, "变更记录")[0]["content"], "变更记录")
        self.assertFalse(search(reader, "原始"))
        self.assertFalse(reader.in_transaction)

    def test_cross_source_same_identifiers(self):
        self.write(chat("g", msg("1", "敏感信息")))
        self.ingest("other")
        self.write(chat("g", msg("2", "公开摘要", reply="1")))
        self.ingest("main")
        result = search(self.conn, "公开", group_id="g")
        self.assertNotIn("敏感", result[0]["context"])
        self.assertFalse(search(self.conn, "敏感", group_id="g"))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.conn:
                self.conn.execute("INSERT INTO embeddings VALUES(999,'bad',x'FF')")

    def test_jsonl_and_long_messages(self):
        original = "合同文本" * 2000 + "模拟索引号" + "123" * 3
        doc = chat("g", msg("1", original))
        row = doc.pop("messages")[0]
        doc.pop("members")
        lines = [dict(doc, _type="header"), dict(row, _type="message")]
        (self.folder / "stream.jsonl").write_text("\n".join(map(json.dumps, lines)))
        self.assertEqual(self.ingest()["messages"], 1)
        self.assertLessEqual(self.one("SELECT max(length(CAST(content AS BLOB))) FROM chunks"), 900)
        self.assertEqual(search(self.conn, "123" * 3)[0]["content"], original)
        self.assertEqual(len(search(self.conn, "合同")), 1)

    def test_resume_index(self):
        for gid in ("x", "y"):
            self.write(chat(gid, msg("1", "旧消息"), msg("2", "新消息", ts=2000)), gid + ".json")
        self.ingest()
        events = []
        def fail_second(texts):
            if events:
                raise RuntimeError("模型不可用")
            return embed(texts)
        with self.assertRaises(RuntimeError):
            index_embeddings(self.conn, fail_second, batch_size=2,
                             progress=lambda n, total: events.append((n, total)))
        self.assertEqual(events, [(2, 4)])
        self.assertEqual(self.one("""SELECT count(DISTINCT group_id) FROM chunks
            JOIN embeddings ON chunks.id=embeddings.chunk_id WHERE content LIKE '%新消息%'"""), 2)
        self.assertEqual(index_embeddings(self.conn, embed, limit=1)["remaining"], 1)
        self.assertEqual(index_embeddings(self.conn, embed)["indexed"], 1)
        self.assertEqual(index_embeddings(self.conn, embed)["indexed"], 0)
        with self.assertRaises(ValueError):
            index_embeddings(self.conn, lambda _: [], model="other")
        self.write(chat("x", msg("1", "修正内容"), exported=2000), "x.json")
        self.ingest()
        self.assertEqual(self.one("SELECT count(*) FROM embeddings"), 3)
        self.assertEqual(index_embeddings(self.conn, embed)["indexed"], 1)
        self.assertFalse(search(self.conn, "旧消息", group_id="x", sender_id="none"))
        self.assertEqual(self.one("SELECT count(*) FROM chunks"), self.one("SELECT count(*) FROM chunk_fts"))
        self.assertEqual(self.one("PRAGMA integrity_check"), "ok")


if __name__ == "__main__":
    unittest.main()
