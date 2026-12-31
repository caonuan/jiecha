"""模拟已对账、待对账、媒体任务与相同时间的消息。"""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .. import inbox, management, media, storage


class RecordsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        with closing(storage.connect(self.home / "archive.sqlite3")) as db, db:
            db.executescript("""
                INSERT INTO accounts VALUES('main',NULL);
                INSERT INTO groups VALUES('main','a','群','group',0),('main','b','群','group',0),
                    ('main','p','私聊','private',0);
                CREATE TABLE desktop_groups(local_gid TEXT PRIMARY KEY,main_gid TEXT);
                CREATE TABLE desktop_events(local_gid TEXT,event_id TEXT,message_row INTEGER UNIQUE,provisional INTEGER);
                INSERT INTO desktop_groups VALUES('local-a','a'),('local-b','b');
                INSERT INTO desktop_events VALUES('local-a','media1',1,1),('local-a','match2',2,0),
                    ('local-b','media1',3,1);
            """)
            db.executemany("""INSERT INTO messages VALUES(?,'main',?,?,'sender','Tester','','',?,?,?,NULL,1,0)""", [
                (1, "a", "1", 102, 1, "[图片·机器识别] 蓝天"),
                (2, "a", "2", 101, 25, "已合并"),
                (3, "b", "3", 100, 3, ""),
                (4, "p", "4", 103, 0, "绝密"),
                *[(i, "a", str(i), 99, 0, "内容%_") for i in range(5, 50)],
            ])
        with closing(sqlite3.connect(self.home / "secondary.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE desktop_listener(gid TEXT,title TEXT,gaps INTEGER,checked INTEGER);
                INSERT INTO desktop_listener VALUES('a','群',3,120);
                CREATE TABLE bot_inbox(scope TEXT,event_id TEXT,PRIMARY KEY(scope,event_id));
            """ + media.SCHEMA)
            for gid, kind, status in [("local-a", "image", "published"), ("local-b", "video", "failed")]:
                db.execute("""INSERT INTO desktop_media(scope,event_id,local_gid,kind,token,status,created,due,detail)
                    VALUES(?,'media1',?,?,?, ?,0,0,'private path')""",
                           (inbox._scope(gid), gid, kind, 'secret-' + gid, status))

    def query(self, **values):
        data = dict(group="*", source="desktop", kind="all", query="", since=0, until=0, cursor=None)
        return management.execute(self.home, "records", {**data, **values})

    def test_source_and_media(self):
        result = self.query()
        rows = result["items"]
        self.assertEqual([r["source"] for r in rows], ["desktop", "both", "desktop"])
        self.assertEqual(result["groups"][0]["gaps"], 3)
        self.assertEqual(self.query(kind="text")["groups"][0]["last"], 101)
        self.assertEqual(rows[0]["media"]["status"], "published")
        self.assertEqual(rows[2]["media"]["status"], "failed")
        for private in ("secret-", "private path", "media1", "绝密"):
            self.assertNotIn(private, str(result))
        self.assertEqual([r["id"] for r in self.query(group="a")["items"]], [1, 2])
        self.assertEqual([r["id"] for r in self.query(kind="video")["items"]], [3])
        self.assertEqual(self.query(query="蓝天")["items"][0]["id"], 1)
        self.assertEqual(self.query(source="main")["items"][0]["id"], 2)
        self.assertEqual(len(self.query(query="TEST", since=100, until=102)["items"]), 2)
        self.assertEqual(self.query(query="%_")["items"], [])

    def test_original_is_bound_to_event_and_group(self):
        import hashlib
        from .. import media_store
        raw = b"\xff\xd8\xffsample"
        digest = hashlib.sha256(raw).hexdigest()
        src = self.home / "capture"
        src.write_bytes(raw)
        with closing(sqlite3.connect(self.home / "secondary.sqlite3")) as db, db:
            db.execute("UPDATE desktop_media SET sha=?,bytes=? WHERE local_gid='local-a'", (digest,len(raw)))
        media_store.save(self.home, src, digest, len(raw))
        self.assertTrue(self.query()["items"][0]["media"]["available"])
        self.assertNotIn(digest, str(self.query()))
        self.assertEqual(management.execute(self.home, "original", dict(group="a", id=1))["sha"], digest)
        for group, mid in [("b",1),("a",2),("a",3),("*",1),("p",4)]:
            with self.assertRaises(PermissionError):
                management.execute(self.home, "original", dict(group=group, id=mid))
        path = self.home / "media" / digest[:2] / digest
        path.write_bytes(b"x"*len(raw))
        with self.assertRaises(ValueError):
            media_store.open_original(self.home, digest, len(raw), "image")
        path.unlink()
        path.symlink_to(src)
        self.assertFalse(media_store.present(self.home, digest, len(raw)))

    def test_cursor_and_scope(self):
        first = self.query(source="all")
        second = self.query(source="all", cursor=first["next"])
        self.assertEqual([r["id"] for r in first["items"] + second["items"]], [1, 2, 3, *range(49, 4, -1)])
        self.assertIsNone(second["next"])
        for gid in ("unknown", "p"):
            with self.assertRaises(PermissionError):
                self.query(group=gid)
        for args in [dict(cursor=[1, True, 3]), dict(since=3, until=2), dict(query="x"*241),
                     dict(source="private"), dict(kind="*"), dict(sql="something")]:
            with self.assertRaises(ValueError):
                self.query(**args)
