"""作品只关联到已核实的群和版本。"""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from .. import image_versions, media_store, tasks


class Versions(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        file = self.home/"image"
        file.write_bytes(b"\x89PNG\r\n\x1a\nexample")
        self.image = dict(sha=hashlib.sha256(file.read_bytes()).hexdigest(),size=file.stat().st_size)
        media_store.save(self.home, file, **self.image)
        self.archive = Mock()
        self.archive.execute.return_value.fetchone.return_value = (100, "sender")
        self.archive.execute.return_value.fetchall.return_value = [(7,)]
        self.key = self.post("first")

    def post(self, echo):
        with tasks.database(self.home) as db:
            key = tasks._insert(db, "创作", "image", event=echo)["id"]
            db.execute("UPDATE jobs SET state='done',asset='image',sha=?,size=? WHERE id=?",
                       (self.image["sha"],self.image["size"],key))
            db.execute("INSERT INTO photo_replies VALUES(?,?,?,?,?,?)",(key,"local","群","助手","{}","sent"))
            db.execute("INSERT INTO image_posts VALUES(?,?,?,?,?,NULL,NULL)",(key,"local","群",echo,100))
            return key

    def lookup(self, group="local", title="群", platform=str(9 * 10**18 + 1)):
        return image_versions.published(self.home,self.archive,group,title,(7,"main",platform,1),self.image)

    def test_no_guess_from_simultaneous_messages_or_receipts(self):
        self.archive.execute.return_value.fetchall.return_value = [(7,),(8,)]
        self.assertIsNone(self.lookup())
        self.archive.execute.return_value.fetchall.return_value = [(7,)]
        self.post("second")
        self.assertIsNone(self.lookup())

    def test_binding_is_immutable_and_group_scoped(self):
        self.assertIsNone(self.lookup("other"))
        self.assertIsNone(self.lookup(title="改名"))
        self.assertEqual(self.lookup()["id"],self.key)
        self.assertIsNone(self.lookup(platform=str(9 * 10**18 + 2)))
        self.archive.reset_mock()
        self.assertEqual(self.lookup()["id"],self.key)
        self.archive.execute.assert_not_called()

    def test_private_or_wrong_group_ancestor_denied(self):
        self.lookup()
        with tasks.database(self.home) as db:
            history = tasks.lineage(db,self.key)
            child = tasks._insert(db,"续改","image",event="new",parent=self.key,source=self.image)
            db.execute("INSERT INTO photo_replies VALUES(?,?,?,?,?,?)",
                       (child["id"],"local","群","助手","{}","waiting"))
            job = tasks._get(db,child["id"])
            image_versions.check_branch(db,job,history)
            with self.assertRaises(ValueError):
                image_versions.check_branch(db,dict(job,src_sha="other"),history)
            db.execute("UPDATE image_posts SET gid='other'")
            with self.assertRaises(ValueError):
                image_versions.check_branch(db,job,history)
            db.execute("DELETE FROM image_posts")
            with self.assertRaises(ValueError):
                image_versions.check_branch(db,job,history)
