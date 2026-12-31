"""以临时文件、虚构群和模拟模型覆盖主副号识别，不连接微信或真实模型。"""
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from .. import mac_ai, mac_match, mac_media, media, media_query, media_store


IMAGE = b"\xff\xd8\xffexample"
TEXT = "[图片·机器识别] 画面识别 窗外有树。"


class MacAI(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.side = self.enterContext(closing(sqlite3.connect(self.home / "mac-media.sqlite3")))
        self.side.execute("""CREATE TABLE assets(gid,mid,kind,sha,size,variant,stamp,PRIMARY KEY(gid,mid))""")
        self.queue = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.queue.executescript(media.SCHEMA)

    def asset(self, mid="1", variant="full", data=IMAGE, group="g", kind="image"):
        sha = hashlib.sha256(data).hexdigest()
        path = self.home / "sample"
        path.write_bytes(data)
        media_store.save(self.home, path, sha, len(data))
        with self.side:
            self.side.execute("INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?,?,?)",
                              (group, mid, kind, sha, len(data), variant, 100))
            mac_media.prepare(self.home, self.side)
        return mac_ai.next_job(self.side, (group, mid))

    def test_upgrade_and_late_completion(self):
        old = self.asset(variant="thumb")
        mac_ai.mark(self.side, old, "published", summary=TEXT, origin="model")
        self.assertTrue(mac_ai.replaces_thumb(self.home, "g", "1", "image", TEXT))
        self.assertFalse(mac_ai.replaces_thumb(self.home, "g", "1", "image", TEXT+"。"))
        self.assertIsNone(self.asset(variant="thumb"))
        self.assertFalse(mac_media.lookup(self.home, [(1,"g","1",1)]))
        new = self.asset(data=IMAGE+b"larger")
        mac_ai.mark(self.side, old, "failed", attempt=1)
        self.assertFalse(mac_ai.current(self.side,old))
        self.assertEqual(new, mac_ai.next_job(self.side))
        self.assertFalse(mac_ai.replaces_thumb(self.home, "g", "1", "image", TEXT))
        mac_ai.mark(self.side, new, "published", summary=TEXT, origin="model")
        rows = [(1,"g","1",1),(2,"h","1",1),(3,"g","1",3)]
        self.assertEqual(list(mac_media.lookup(self.home, rows)), [1])
        self.assertEqual(mac_media.statuses(self.home, rows), {1: ("image","published",0,None,"full")})

    def test_incremental_batches(self):
        self.asset()
        self.side.execute("INSERT INTO assets SELECT gid,'2',kind,sha,size,variant,stamp FROM assets WHERE mid='1'")
        mac_media.prepare(self.home, self.side, batch=("other", ["2"]))
        self.assertIsNone(mac_ai.next_job(self.side, ("g","2")))
        mac_media.prepare(self.home, self.side, batch=("g", ["2"]))
        self.assertEqual(mac_ai.next_job(self.side, ("g","2"))["status"],"pending")

    def test_jpeg_trailer_only_on_copy(self):
        path = self.home / "tmp"
        image = IMAGE+b"\xff\xd9"
        for raw,want in [(image+b"x"*24,image),(image,image),(image+b"x"*65,image+b"x"*65),
                         (b"not-jpeg"+image+b"x",b"not-jpeg"+image+b"x")]:
            path.write_bytes(raw)
            mac_ai.trim_jpeg_copy(path)
            self.assertEqual(path.read_bytes(),want)

    def test_non_standard_image_rejected_unless_precomputed(self):
        raw = b"UNSUPPORTED-CONTAINER-DATA"
        job = self.asset(data=raw)
        with self.assertRaises(FileNotFoundError):
            mac_ai.source(self.home, self.side, job)
        preview_sha = hashlib.sha256(IMAGE).hexdigest()
        preview_path = self.home / "preview"
        preview_path.write_bytes(IMAGE)
        media_store.save(self.home, preview_path, preview_sha, len(IMAGE))
        with self.side:
            mac_media.prepare(self.home, self.side, precomputed={job["sha"]: (preview_sha, len(IMAGE))})
        self.assertEqual(mac_ai.source(self.home, self.side, job), (preview_sha, len(IMAGE)))

    def test_cache_and_group_isolation(self):
        job = self.asset()
        mac_ai.mark(self.side, job, "published", summary=TEXT, origin="model")
        for group in ("g","other"):
            second = self.asset(mid="2", group=group)
            result = mac_ai.reusable(self.home,self.side,second,second["sha"],len(IMAGE),None,None)
            self.assertEqual(result, (TEXT,"cache") if group=="g" else None)
        self.assertEqual(self.side.execute("SELECT count(*) FROM assets").fetchone()[0],3)
        self.assertEqual(len(list((self.home/"media").glob("*/*"))),1)

    def test_equivalence_and_priority(self):
        job = self.asset()
        def reuse(status, body=TEXT):
            return mac_ai.reusable(self.home,self.side,job,job["sha"],len(IMAGE),(1,body,None,None),
                                   (job["sha"],len(IMAGE),status,None))
        self.assertEqual(reuse("published"), (TEXT,"desktop"))
        self.assertIsNone(reuse("published","[图片]"))
        self.assertIsNone(reuse("failed"))
        self.assertIsNone(reuse("pending"))
        self.assertFalse(mac_ai.safe("video",TEXT))
        pixels = bytes(range(256))*108
        with patch.object(mac_match, "sample", side_effect=[(pixels,(512,511)),(pixels,(512,512)),
                                                          (pixels,(512,511)),(pixels,(1024,1024))]):
            args = self.home,"image",("left",1),("right",2)
            self.assertTrue(mac_match.same(*args,for_reuse=True))
            self.assertFalse(mac_match.same(*args,for_reuse=True))
        self.assertFalse(mac_match.same(self.home,"video",("left",1),("right",2)))

    def test_ambiguous_and_flat_images(self):
        pairs = [(1,4),(1,5),(2,6),(3,6),(7,8)]
        self.assertEqual(mac_match.unique(pairs),[(7,8)])
        self.assertFalse(mac_match.similar(bytes(100),bytes(100)))
        self.assertFalse(mac_match.similar(bytes(range(256)),bytes(reversed(range(256)))))

    def test_retry_does_not_run_model_twice(self):
        job = self.asset()
        result = dict(kind="image",duration=0,frames=1,audio="none",visual="窗外有树。",speech="")
        db = Mock()
        db.execute.return_value.fetchone.return_value = None
        with patch.object(mac_ai.pg, "Archive", return_value=db), \
             patch.object(mac_ai, "target", return_value=(1,"[图片]",None,None)), \
             patch.object(mac_ai.media_decode, "analyze", return_value=result) as model, \
             patch.object(mac_ai, "publish", side_effect=[TimeoutError,None]) as publish:
            mac_ai.process(self.home,self.side,self.queue,None,job)
            self.side.execute("UPDATE mac_jobs SET due=0")
            retry = mac_ai.next_job(self.side)
            self.assertEqual((retry["status"],retry["summary"]),("ready",TEXT))
            mac_ai.process(self.home,self.side,self.queue,None,retry)
            self.assertEqual(model.call_count,1)
            self.assertEqual(publish.call_count,2)

    def test_primary_or_desktop_fallback(self):
        job = self.asset()
        mac_ai.mark(self.side,job,"published",summary=TEXT,origin="model")
        desktop = dict(local_gid="local",event_id="event",kind="image")
        db = Mock()
        db.execute.return_value.fetchone.side_effect = [("g",),("g","1",TEXT),("g",),("g","2",TEXT)]
        with patch.object(mac_ai.pg,"Archive",return_value=db), patch.object(mac_match,"reconcile"):
            self.assertTrue(mac_ai.prefer_main(self.home,self.queue,None,desktop))
            self.assertFalse(mac_ai.prefer_main(self.home,self.queue,None,desktop))
        with patch.object(mac_ai.pg,"Archive",side_effect=TimeoutError):
            self.assertFalse(mac_ai.prefer_main(self.home,self.queue,None,desktop))

    def test_keep_manual_content(self):
        job = self.asset()
        job.update(summary=TEXT,origin="model")
        db = Mock()
        db.__enter__ = Mock(return_value=db)
        db.__exit__ = Mock(return_value=False)
        with patch.object(mac_ai.pg, "Archive", return_value=db), \
             patch.object(mac_ai.indexer, "writer_lock", return_value=nullcontext()), \
             patch.object(mac_ai, "target", return_value=(1,"手工说明",None,None)):
            mac_ai.publish(self.home,self.side,job)
        db.execute.assert_not_called()
        self.assertEqual(self.side.execute("SELECT status FROM mac_jobs").fetchone()[0],"preserved")

    def test_main_only_catalog(self):
        self.asset()
        self.asset(mid="2")
        db = Mock()
        db.execute.return_value.fetchall.return_value = [(10,"g","1",1,95,None),(11,"g","2",1,94,"desktop")]
        jobs = media_query.catalog(self.home,"local",100,None,archive_db=db,group="g")
        self.assertEqual([j["event_id"] for j in jobs],["main:10"])
        self.assertEqual(db.execute.call_args.args[1],("local","g",100))
        self.assertFalse(media_query.catalog(self.home,"local",100,None,archive_db=db,group="local"))
