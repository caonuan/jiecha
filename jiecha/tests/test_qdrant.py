"""仅用临时 SQLite 和内存中的模拟服务，覆盖双库同步、范围和降级。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .. import indexer, ingest, qdrant, search, storage
from .test_data import chat, msg


def embed(texts):
    return [[1.0] + [0.0] * (qdrant.DIM - 1) for _ in texts]


class Mirror(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.src = self.home / "in"
        self.src.mkdir()
        path = self.home / "archive.sqlite3"
        self.db = storage.connect(path)
        self.addCleanup(self.db.close)
        self.enterContext(patch.object(qdrant, "ARCHIVE", path))
        self.remote = {}
        self.info = None
        self.calls = self.enterContext(patch.object(qdrant, "request", side_effect=self.request))
        for gid in ["roomA", "roomB", "private"]:
            self.write(gid)
        ingest.import_directory(self.db, self.src)
        ingest.import_directory(self.db, self.src, account_id="other")
        search.index_embeddings(self.db, embed)

    def write(self, gid, body="原文", ts=100, exported=1000):
        doc = chat(gid, msg("1", body, sender="wxid_fixture", ts=ts),
                   msg("2", "第二段", ts=2000), exported=exported,
                   kind="private" if gid == "private" else "group")
        (self.src / (gid + ".json")).write_text(json.dumps(doc))

    def request(self, method, suffix="", data=None, **kwargs):
        if method == "GET":
            if self.info:
                self.info["points_count"] = len(self.remote)
            return self.info
        if method == "PUT" and not suffix:
            self.info = dict(config=dict(metadata=data["metadata"], params=dict(vectors=data["vectors"])),
                             status="green", payload_schema={})
        elif suffix.startswith("/index"):
            self.info["payload_schema"][data["field_name"]] = {}
        elif suffix == "/points/scroll":
            return dict(points=list(self.remote.values()), next_page_offset=None)
        elif suffix == "/points?wait=true":
            for p in data["points"]:
                self.remote[p["id"]] = p
        elif suffix == "/points/delete?wait=true":
            for cid in data["points"]:
                del self.remote[cid]
        elif suffix == "/points/query":
            self.query = data
            # 模拟远端无视所有过滤条件，测试本地是否仍能拦住。
            return dict(points=[dict(id=cid, score=1.) for cid in self.remote])
        else:
            self.fail(suffix)

    def test_migration_filters_and_recheck(self):
        result = qdrant.reconcile(self.db, enable=True)
        self.assertEqual(result, dict(points=4, upserted=4, removed=0))
        self.assertEqual(qdrant.reconcile(self.db)["upserted"], 0)
        self.assertEqual(set(self.info["payload_schema"]), set(qdrant.INDEXES))
        payload = json.dumps(self.remote, ensure_ascii=False)
        for private in ("原文", "roomA", "wxid_fixture", "星舟", "private"):
            self.assertNotIn(private, payload)
        rows = search.search(self.db, "无词面命中", embed=embed, group_id="roomA",
                             sender_id="wxid_fixture", since=100, until=2000)
        self.assertEqual([r["content"] for r in rows], ["原文"])
        self.assertEqual([r["group_id"] for r in rows], ["roomA"])
        must = self.query["filter"]["must"]
        self.assertEqual([m["key"] for m in must], ["room", "authors", "start", "end"])
        self.assertEqual(must[-1]["range"], {"lt": 2000})
        self.assertTrue(self.query["params"]["exact"])
        self.assertNotIn("wxid_fixture", str(must))
        self.assertEqual(len(search.search(self.db, "无词面命中", embed=embed, limit=10)), 6)
        self.assertFalse(self.query["filter"]["must"])
        self.assertIn("hnsw_ef", self.query["params"])

    def test_import_repair_and_auto_index(self):
        qdrant.reconcile(self.db, enable=True)
        self.write("roomA", body="修改内容", exported=3000)
        ingest.import_directory(self.db, self.src)
        self.assertFalse(qdrant.state(self.db)["ready"])
        with patch.object(indexer.models, "embed", side_effect=embed):
            result = indexer.run_index(self.home)
        self.assertEqual(result["qdrant"], dict(points=4, upserted=1, removed=1))
        self.write("roomA", body="修改内容", ts=200, exported=4000)
        ingest.import_directory(self.db, self.src)
        self.assertEqual(qdrant.reconcile(self.db), dict(points=4, upserted=1, removed=0))
        self.remote.pop(next(iter(self.remote)))
        self.assertEqual(qdrant.reconcile(self.db)["upserted"], 1)

    def test_pending_and_failure(self):
        self.db.execute("DELETE FROM embeddings")
        self.db.commit()
        search.index_embeddings(self.db, embed, limit=3)
        qdrant.reconcile(self.db, enable=True)
        search.index_embeddings(self.db, embed)
        self.assertEqual(indexer.status(self.db)["qdrant"]["queued"], 3)
        self.assertEqual(len(search.search(self.db, "近义", group_id="roomA", embed=embed)), 2)
        self.calls.side_effect = qdrant.Unavailable()
        with self.assertRaises(qdrant.Unavailable):
            qdrant.reconcile(self.db)
        self.assertEqual(indexer.status(self.db)["qdrant"]["queued"], 3)
        with patch(__name__ + ".embed", wraps=embed) as model:
            self.assertEqual(len(search.search(self.db, "近义", group_id="roomB", embed=model)), 2)
            model.assert_called_once()
        self.calls.reset_mock()
        self.assertTrue(search.search(self.db, "原文", group_id="roomA"))
        self.calls.assert_not_called()

    def test_wrong_collection_and_alternate_home(self):
        qdrant.reconcile(self.db, enable=True)
        self.info["config"]["metadata"] = {}
        with self.assertRaises(qdrant.Unavailable):
            qdrant.reconcile(self.db)
        self.assertEqual(len(self.remote), 4)
        self.calls.reset_mock()
        with patch.object(qdrant, "ARCHIVE", self.home / "other.sqlite3"):
            with self.assertRaises(ValueError):
                qdrant.reconcile(self.db, enable=True)
            self.assertEqual(len(search.search(self.db, "近义", group_id="roomA", embed=embed)), 2)
        self.calls.assert_not_called()

    def test_recent_member_candidates_share_vector_and_recheck_local_scope(self):
        now = 500 * 86400
        rows = [msg(str(i), "旧记录", ts=1000+i*2000) for i in range(35)]
        rows.extend([msg("fresh", "近期观点", ts=now-3600),
                     msg("weak", "无关发言", ts=now-1800),
                     msg("someone", "旁人观点", ts=now-5, sender="other")])
        (self.src / "added.json").write_text(json.dumps(chat("added", *rows, exported=now)))
        ingest.import_directory(self.db, self.src)

        def vectors(texts):
            def vector(text):
                cosine = (1.0 if text == "关键词" else 0.56 if "近期观点" in text
                          else 0.2 if "无关发言" in text else 0.62)
                return [cosine, (1 - cosine**2)**0.5] + [0.] * (qdrant.DIM - 2)
            return [vector(t) for t in texts]

        search.index_embeddings(self.db, vectors)
        kwargs = dict(group_id="added", sender_id="a", limit=3, now=now, embed=vectors)
        local = search.search(self.db, "关键词", **kwargs)
        self.assertEqual(local[0]["message_id"], "fresh")
        self.assertTrue(all(h["content"] == "旧记录" for h in search.search(
            self.db, "关键词", recent=False, **kwargs)))
        qdrant.reconcile(self.db, enable=True)
        ids = dict(self.db.execute("""SELECT m.message_id,c.id FROM chunks c
            JOIN messages m ON c.first_id=m.id WHERE c.group_id='added'"""))
        old = {ids[str(i)]: .62 for i in range(30)}
        other = self.db.execute("SELECT id FROM chunks WHERE group_id='roomB' LIMIT 1").fetchone()[0]
        with patch.object(qdrant, "query", side_effect=[old, {ids["fresh"]: .56,
                          ids["someone"]: .99, other: .98}]) as remote:
            hits = search.search(self.db, "关键词", **kwargs)
            self.assertEqual([h["content"] for h in hits], ["近期观点", "旧记录", "旧记录"])
            first, second = remote.call_args_list
            self.assertIs(first.args[1], second.args[1])
            self.assertEqual(second.args[2:], ("added", "a", now-30*86400, now+1, 3))

    def test_snapshot_does_not_clear_later_embeddings(self):
        with self.db:
            self.db.execute("DELETE FROM embeddings")
        search.index_embeddings(self.db, embed, limit=3)
        writer = storage.connect(self.home / "archive.sqlite3")
        self.addCleanup(writer.close)

        def append_while_uploading(*args, **kwargs):
            if args[1:2] == ("/points?wait=true",):
                search.index_embeddings(writer, embed)
            return self.request(*args, **kwargs)

        self.calls.side_effect = append_while_uploading
        self.assertEqual(qdrant.reconcile(self.db, enable=True)["points"], 2)
        self.assertEqual(indexer.status(self.db)["qdrant"]["queued"], 3)
        self.assertEqual(qdrant.reconcile(self.db)["upserted"], 2)
        self.assertEqual(indexer.status(self.db)["qdrant"]["queued"], 0)

    def test_interrupted_upload_resumes_without_reembedding(self):
        def disconnect(*args, **kwargs):
            result = self.request(*args, **kwargs)
            if args[1:2] == ("/points?wait=true",):
                raise qdrant.Unavailable()
            return result

        self.calls.side_effect = disconnect
        with self.assertRaises(qdrant.Unavailable):
            qdrant.reconcile(self.db, enable=True)
        self.assertFalse(qdrant.state(self.db)["enabled"])
        self.calls.side_effect = self.request
        self.assertEqual(qdrant.reconcile(self.db, enable=True)["upserted"], 0)
        self.assertTrue(qdrant.state(self.db)["ready"])
