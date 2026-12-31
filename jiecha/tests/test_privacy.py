"""匿名样本验证。所有输入由临时目录和模拟接口生成。"""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from .. import group_knowledge, live, models, safety, scope, settings, tracking, voice, websearch
from ..eval import local_api, social_arena, social_cases
from ..eval.world import BENCH_NOW, OUTSIDE_CANARIES, seed_sandbox


class LocalAPI(unittest.TestCase):
    def test_numeric_loopback_only(self):
        for addr in ("http://127.0.0.1:8004/v1", "http://[::1]:8020/v1/"):
            with self.subTest(addr=addr):
                self.assertEqual(local_api.endpoint(addr)[-1], "/v1/chat/completions")

    def test_external_destination_is_rejected_before_connect(self):
        with patch("socket.socket.connect", side_effect=AssertionError) as connect:
            for address in ("https://example.invalid:8443/v1", "http://localhost:8000",
                            "http://127.0.0.1.example.invalid:8000", "https://127.0.0.1:80@other.invalid",
                            "https://[::1]:8443/redirect", "http://127.0.0.1:65536/v1",
                            "http://127.0.0.1:0/v1", "http://127.0.0.1:8000/v1?target=demo"):
                with self.subTest(address=address), self.assertRaises(ValueError):
                    local_api.complete(address, "mock", [])
            connect.assert_not_called()

    def test_both_arena_roles_share_the_same_boundary(self):
        with patch("socket.socket.connect", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                social_arena._llm_call([], mode="openai", base_url="https://example.invalid", model_name="test")

    def test_redirects_cannot_forward_headers(self):
        with patch.object(local_api.http.client, "HTTPConnection") as client:
            conn = client.return_value
            conn.getresponse.return_value.status = 307
            with self.assertRaises(RuntimeError):
                local_api.complete("http://127.0.0.1:8102/v1", "fake", [], api_key="fixture")
            client.assert_called_once()
            conn.request.assert_called_once()
            conn.close.assert_called_once()

    def test_proxy_settings_do_not_change_destination(self):
        data = {"choices": [{"message": {"content": "同意"}}]}
        with patch.dict(os.environ, HTTP_PROXY="http://proxy.invalid"), \
                patch.object(local_api.http.client, "HTTPConnection") as client:
            conn = client.return_value
            conn.getresponse.return_value.status = 200
            conn.getresponse.return_value.read.return_value = json.dumps(data).encode()
            text = local_api.complete("http://127.0.0.1:8102/v1", "fake", [], api_key="fixture")
            self.assertEqual(text, "同意")
            self.assertEqual(client.call_args.args, ("127.0.0.1", 8102))
            self.assertEqual(conn.request.call_args.args[1], "/v1/chat/completions")
            self.assertNotIn(b"fixture", conn.request.call_args.args[2])

    def test_malformed_output_tags(self):
        for label in ("/tmp", "../report", "relative/path", "bad\nname", "a" * 65):
            with self.subTest(label=label), self.assertRaises(ValueError):
                local_api.run_label(label)
        self.assertEqual(local_api.run_label("演示-v1"), "演示-v1")


class PublicBoundary(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_generic_identity(self):
        self.assertEqual(voice.friend()["name"], "接茬")
        self.assertEqual(live.addressed("@接茬\u2005你好", "接茬"), "你好")
        self.assertFalse(live.addressed("@其他\u2005你好", "接茬"))

    def test_credential_source_is_explicit(self):
        with patch.dict(os.environ, {settings.KEY_ENV: "local-fixture"}, clear=True):
            self.assertEqual(models._api_key(), "local-fixture")
        # 独立安装默认允许免密本机回环服务（如本地 Ollama/llama.cpp），不会隐式搜寻外部凭据文件。
        with patch.dict(os.environ, {}, clear=True), patch.object(models, "KEY_FILE", self.home / "empty"):
            if getattr(settings, "REQUIRE_CHAT_KEY", False):
                with self.assertRaises(FileNotFoundError):
                    models._api_key()
            else:
                self.assertEqual(models._api_key(), "")
        # 显式指定不存在的凭据文件，或宿主强制要求密钥时，仍必须显式报错。
        with patch.dict(os.environ, {settings.KEY_FILE_ENV: str(self.home / "missing")}, clear=True):
            with self.assertRaises(FileNotFoundError):
                models._api_key()
        with patch.dict(os.environ, {}, clear=True), patch.object(models, "KEY_FILE", self.home / "empty"), \
                patch.object(settings, "REQUIRE_CHAT_KEY", True):
            with self.assertRaises(FileNotFoundError):
                models._api_key()

    def test_symlinked_credential_file_is_refused(self):
        source = self.home / "fixture"
        source.write_text("API_KEY=fixture")
        path = self.home / "alias"
        path.symlink_to(source)
        with patch.dict(os.environ, {settings.KEY_FILE_ENV: str(path)}, clear=True):
            with self.assertRaises(PermissionError):
                models._api_key()

    def test_private_terms_never_reach_search(self):
        fetch = Mock(side_effect=AssertionError)
        for text in ("接 茬 的记录", "同事的手机号", "我们的小区", "内网地址", "我的账号",
                     "私聊内容", "群里刚才的语音", "截图中的邮箱", "家庭住址"):
            with self.subTest(term=text):
                self.assertFalse(websearch.search_direct(text, search_fn=fetch, trace=Mock()))
        fetch.assert_not_called()

    def test_public_query_does_not_send_the_conversation_prefix(self):
        fetch = Mock(return_value={"results": []})
        websearch.search_direct("我们刚才说的彩笔价格", search_fn=fetch, trace=Mock())
        self.assertEqual(fetch.call_args.args[0], "彩笔价格")
        fetch.reset_mock()
        websearch.search_direct("我们刚才聊的同事家庭住址", search_fn=fetch, trace=Mock())
        fetch.assert_not_called()

    def test_member_tokens_do_not_go_to_search(self):
        directory = Mock()
        directory.targets.side_effect = lambda text: ["a"] if "星舟" in text else []
        fetch = Mock(side_effect=AssertionError)
        for text in ("星舟的收藏", "星 舟的收藏", "星\u200b舟的收藏"):
            self.assertFalse(websearch.search_direct(text, search_fn=fetch, trace=Mock(), directory=directory))
        fetch.assert_not_called()

    def test_duplicate_titles_are_not_authority(self):
        with self.assertRaises(PermissionError):
            scope.restrict({"transport": "desktop", "groups": {
                "a": {"title": "模拟房间"}, "b": {"title": "模拟房间"}}}, "a")

    def test_unknown_room_has_no_personas(self):
        cfg = {"groups": {"a": {"persona": "demo"}}, "personas": {"demo": {"name": "星舟"}}}
        result = scope.restrict(cfg, "missing")
        self.assertEqual(result["groups"], {})
        self.assertEqual(result["personas"], {})

    def test_private_archive_is_not_embedded_in_fixtures(self):
        inputs = []
        def embed(texts):
            inputs.extend(texts)
            return [[1.0] for _ in texts]
        seed_sandbox(self.home, bound_gid="local-fixture", embed_fn=embed)
        self.assertTrue(inputs)
        self.assertFalse(any(v in s for s in inputs for v in OUTSIDE_CANARIES))

    def test_model_text_is_not_in_diagnostics(self):
        self.assertFalse(settings.TRACE_MODEL_TEXT)
        marker = "合成诊断探针"
        with tracking.Trace(self.home, "demo", "chat", "演示") as trace:
            trace.record("chat/completions",
                         dict(model=marker, messages=[dict(role="user", content=marker)]),
                         dict(choices=[dict(message=dict(content=marker))]), time.monotonic(), None)
            trace.record("embeddings", dict(model=marker, input=[marker]), {}, time.monotonic(), None)
        detail = tracking.detail(self.home, "demo", trace.id)
        self.assertNotIn(marker, repr(detail))
        self.assertEqual(detail["calls"], 2)

    def test_nested_secret_redaction(self):
        marker = "unit-test-value"
        data = {"first": json.dumps({"password": marker}), "second": [{"api_key": marker}]}
        self.assertNotIn(marker, json.dumps(safety.clean(data)))
        self.assertTrue(safety.violation(json.dumps(data)))

    def test_duplicate_secret_keys(self):
        text = '{"token":"first-fixture","token":"second-fixture"}'
        masked = safety.redact(text)
        self.assertNotIn("first-fixture", masked)
        self.assertNotIn("second-fixture", masked)

    def test_scope_is_preserved_in_tracking(self):
        with self.assertRaises(PermissionError):
            with tracking.Trace(self.home, "demo", "chat", "演示") as trace:
                trace.step("tool", dict(group_id="other", count=1))

    def test_event_updates_do_not_cross_rooms(self):
        with closing(group_knowledge._connect(self.home)) as db, db:
            for gid, body, action, ts in (("a", "东馆", "new", 1), ("b", "南馆", "new", 2),
                                           ("a", "西馆", "update", 3)):
                group_knowledge.apply_events(db, gid, [dict(topic="展览", summary=body, action=action)],
                                             valid_from=BENCH_NOW + ts, now=BENCH_NOW + ts)
        def locations(gid):
            data = group_knowledge.load_for_group(self.home, gid, now=BENCH_NOW + 10)
            return [item["summary"] for item in data["events"]]
        self.assertEqual(locations("a"), ["西馆"])
        self.assertEqual(locations("b"), ["南馆"])
        self.assertEqual(locations("c"), [])

    def test_arena_artifacts_are_portable(self):
        marker = "fixture-model-do-not-export"
        case, = social_cases.select_cases(case_ids=["BW-01"])
        def candidate(label):
            dest = self.home / label
            dest.mkdir()
            rec = social_arena.run_single_case(case, mock_reply=lambda *args: "先给纸星灯颁奖")
            summary = social_arena.summarize_arena_run([rec], label=label, model_name=marker, commit=marker)
            (dest / "summary.json").write_text(json.dumps(summary))
            (dest / "transcripts.jsonl").write_text(json.dumps(rec) + "\n")
            return dest
        dest = self.home / "compare"
        social_arena.battle_runs(candidate("first"), candidate("next"), out_dir=dest,
                                 judge_fn=lambda _: '{"winner":"TIE","reason":"same"}')
        self.assertTrue((dest / "pairs.json").is_file())
        for artifact in dest.iterdir():
            text = artifact.read_text()
            self.assertNotIn(str(self.home), text)
            self.assertNotIn(marker, text)
