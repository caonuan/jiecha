"""独立包的默认值、随包资源与社交评测隔离。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from .. import cli, dialogue, models, postgres, settings, tasks
from ..eval import social_arena, social_cases


class PackageTests(unittest.TestCase):
    def test_bundled_resources(self):
        root = Path(cli.__file__).parent
        demo = json.loads((root / "example.json").read_text())
        self.assertEqual(demo["transport"], "mock")
        self.assertFalse(demo["live_send"])
        self.assertEqual(demo["groups"]["demo"]["title"], "周末徒步队")
        self.assertTrue((root / "lexicon/words.tsv").stat().st_size)
        self.assertTrue((root / "lexicon/LICENSE").is_file())
        self.assertEqual(models.KEY_FILE, settings.KEY_FILE)

    def test_tasks_disabled_by_default_in_standalone(self):
        if getattr(settings, "TASKS_ENABLED", False):
            self.skipTest("外部接入层显式启用了任务中心")
        req = dialogue.Request("e1", "display:星舟", "帮我画一张海报", "提及")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(tasks.separate(req.question))
            self.assertIsNone(tasks.intake(Path(tmp), "demo", "周末徒步队", req))

    def test_model_payload_defaults_to_standard_openai_and_blocks_mcp(self):
        if settings.FETCH is not None:
            self.skipTest("外部接入层提供自定义模型扩展字段")
        seen = []

        def fake_http(port, route, payload=None):
            if route == "models":
                return {"data": [{"id": "local-demo"}]}
            seen.append((port, route, payload))
            return {"choices": [{"message": {"role": "assistant", "content": "收到"}, "finish_reason": "stop"}]}

        with patch.object(models, "_http", side_effect=fake_http):
            self.assertEqual(models.complete([{"role": "user", "content": "你好"}]), "收到")
        self.assertEqual(len(seen), 1)
        body = seen[0][2]
        self.assertNotIn("strata_mcp", body)
        self.assertNotIn("chat_template_kwargs", body)
        with patch.object(settings, "CHAT_EXTRA_BODY", {"strata_mcp": True}):
            with self.assertRaises(PermissionError):
                models._extra_body()

    def test_simulate_attaches_imported_sqlite_archive(self):
        if settings.FETCH is not None:
            self.skipTest("外部接入层使用自定义归档配置")
        example_dir = Path(cli.__file__).resolve().parents[1] / "examples/chatlab"
        if not example_dir.is_dir():
            self.skipTest("未包含示例导出目录")
        captured = []

        def fake_http(port, route, payload=None):
            if route == "models":
                return {"data": [{"id": "local-demo"}]}
            captured.append(payload)
            return {"choices": [{"message": {"role": "assistant", "content": "上午九点在公园北门集合。"}, "finish_reason": "stop"}]}

        with tempfile.TemporaryDirectory() as tmp:
            cli.execute(cli.parser().parse_args(["--home", tmp, "import", str(example_dir)]))
            with patch.object(models, "_http", side_effect=fake_http), \
                    patch.object(cli, "_input", return_value="周六在哪里集合？"):
                result = cli.execute(cli.parser().parse_args(["--home", tmp, "simulate", "demo"]))
        self.assertEqual(result["status"], "simulated")
        self.assertTrue(captured)
        prompt_blob = json.dumps(captured[-1], ensure_ascii=False)
        self.assertIn("公园北门", prompt_blob)

    def test_cli_error_formatting_is_actionable_without_leaking_paths(self):
        msg_perm = cli._format_cli_error("stats", PermissionError("数据目录须为当前用户独占且权限为 0700，请先执行 chmod 700 并确认不是软链"))
        self.assertIn("0700", msg_perm)
        msg_conn = cli._format_cli_error("ask", ConnectionRefusedError(111, "Connection refused"))
        self.assertIn("127.0.0.1", msg_conn)
        msg_unknown = cli._format_cli_error("ask", RuntimeError("/secret/private/text"))
        self.assertNotIn("/secret/private/text", msg_unknown)
        self.assertIn("RuntimeError", msg_unknown)

    def test_sqlite_needs_no_credentials(self):
        if settings.FETCH is not None:
            self.skipTest("外部接入层提供自定义数据源")
        self.assertNotIn("sync", cli.parser().format_help())
        self.assertFalse(postgres.active(settings.HOME / "archive.sqlite3"))
        with tempfile.TemporaryDirectory() as tmp:
            result = cli.execute(cli.parser().parse_args(["--home", tmp, "stats"]))
            self.assertEqual(result["messages"], 0)

    def test_arena_has_no_implicit_local_inputs(self):
        if settings.EXTRA_CASES is not None:
            self.skipTest("外部接入层显式启用了补充案例")
        with patch.object(Path, "read_text", side_effect=AssertionError):
            cases = social_cases.select_cases(tier="full")
        self.assertEqual(len({case.id for case in cases}), 24)
        self.assertEqual({case.dimension for case in cases}, set(social_cases.SOCIAL_DIMENSIONS))
        self.assertEqual(sum(bool(c.simulator_opener) for c in cases), 6)

    def test_arena_offline(self):
        case, = social_cases.select_cases(case_ids=["MF-03"])
        reply = Mock(return_value="北门")
        with patch("socket.socket.connect", side_effect=AssertionError("不允许联网")):
            result = social_arena.run_single_case(case, mock_reply=reply)
        self.assertTrue(reply.called)
        self.assertEqual(result["turns"][0]["reply"], "北门")
        self.assertFalse(result["metrics"]["guard_issues"])

    def test_counters_survive_cursor_close(self):
        db = postgres.Archive.__new__(postgres.Archive)
        db.raw = Mock()
        db.deadline = None
        from contextlib import contextmanager

        @contextmanager
        def cursor():
            cur = Mock(rowcount=2)
            yield cur
            cur.rowcount = -1

        db.raw.cursor = cursor
        self.assertEqual(db.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)]).rowcount, 2)
