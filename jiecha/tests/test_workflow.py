"""用虚构聊天走完整入口，模拟本群隔离、错误身份、原文污染和增量更新。"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .. import cli, models, people, sharing, storage


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.src = self.home / "input"
        self.src.mkdir()
        self.db = storage.connect(self.home / "archive.sqlite3")
        self.addCleanup(self.db.close)
        for group in ["g", "h", "private"]:
            rows = []
            def row(key, who, ts, text, ref=None):
                rows.append(dict(platformMessageId=key, sender=who, timestamp=ts,
                                 accountName=who, content=text, type=0, replyToMessageId=ref))
            row("before", "a", 999, "秘密旧事")
            row("one", "a", 1001, "@纸船\u2005 周末在哪集合呀")
            row("two", "b", 1002, "展馆北门" if group=="g" else "秘密位置", "one")
            row("three", "c", 94000, "@纸船\u2005 再确认下时间")
            row("four", "b", 94002, "下午呀", "three")
            for i in range(8):
                row(str(i), "b", 94003+i, "这是一条用来测试风格的消息")
            row("after", "a", 200000, "秘密计划")
            typ = "private" if group == "private" else "group"
            (self.src / (group + ".json")).write_text(json.dumps(dict(
                meta=dict(groupId=group, name="周末", type=typ), messages=rows,
                members=[], chatlab=dict(exportedAt=203700))))
        self.cmd("import", str(self.src))

    def cmd(self, *command, stdin=""):
        with patch("sys.stdin", io.StringIO(stdin)):
            return cli.execute(cli.parser().parse_args(["--home", str(self.home), *command]))

    def test_scope(self):
        def lookup(group, question):
            return sharing.group_search(self.home, question, group_id=group, limit=5, embed=None)
        with self.assertRaises(PermissionError):
            lookup("private", "秘密")
        self.assertTrue(lookup("g", "北门"))
        self.assertFalse(lookup("h", "北门"))
        self.assertNotIn("秘密位置", json.dumps(lookup("g", "北门"), ensure_ascii=False))
        self.assertTrue(lookup("g", "旧事"))
        self.assertTrue(lookup("g", "计划"))

    def test_people(self):
        self.assertFalse(self.cmd("people","--name","纸船"))
        hints = self.cmd("aliases")
        self.assertEqual(len(hints),2)
        h = hints[0]
        self.assertEqual(self.cmd("message",str(h["evidence"][0][0]))["sender_id"],"a")
        for action,n in [("accept",1),("reject",0),("undo",0)]:
            self.cmd("review",str(h['person_id']),h['group_id'],action,stdin=h["name"])
            self.assertEqual(len(self.cmd("people","--name","纸船")),n)
        self.assertEqual(len(self.cmd("aliases")),2)

    def test_model_evidence(self):
        pid = self.cmd("people","--name","b")[0]["person_id"]
        def generate(messages):
            valid = next(iter(json.loads(messages[1]["content"])))
            return json.dumps([dict(kind="兴趣",value="骑车",evidence=[valid]),
                               dict(kind="兴趣",value="错误",evidence=["-1"]),
                               dict(kind="处事倾向",value="不能据一条下结论",evidence=[valid])])
        result = people.profile(self.db,pid,"g",generate)
        self.assertEqual(len(result["observations"]),1)
        self.assertEqual(result["observations"][0]["value"],"骑车")
        calls = []
        def write(messages):
            calls.append(messages)
            return "短句"
        self.assertEqual(people.rewrite(self.db,pid,"g","周末见",write)["status"],"private_preview")
        self.assertNotIn("测试风格",str(calls[1]))

    def test_dry_run(self):
        from .scripted import respond
        with patch.object(models, "complete", side_effect=respond(lambda _: "北门见")):
            r=self.cmd("simulate","demo",stdin="哪里见？")
            self.assertEqual(r["status"],"simulated")
            self.assertEqual(self.cmd("simulate","g",stdin="哪里见？")["status"],"ignored")
            r=self.cmd("draft","demo",stdin="时间")
            self.assertEqual(self.cmd("confirm",r["draft_id"])["status"],"simulated")
            self.assertEqual(self.cmd("confirm",r["draft_id"])["status"],"duplicate")
            answer=self.cmd("ask","--keyword","--group","g",stdin="北门")
            self.assertEqual(answer["sources"][0]["group_id"],"g")

    def test_incremental(self):
        self.assertEqual(self.cmd('import',str(self.src))['inserted'],0)
        self.assertEqual(self.cmd('stats')['messages'],42)
        with patch.object(models,"embed",side_effect=lambda texts:[[1,0] for _ in texts]):
            self.assertEqual(self.cmd("index","--limit","1")["indexed"],1)
            self.assertGreater(self.cmd('stats')['pending'],0)
            self.assertEqual(self.cmd("index")["remaining"],0)
            self.assertEqual(self.cmd("index")["indexed"],0)
