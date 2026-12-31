"""只在临时目录协调模型调用，禁止访问实际推理服务。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from .. import autonomous, inference_priority as priority, models, postgres


class PriorityTest(TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(priority, "_runtime", self.tmp))
        self.enterContext(patch.object(models, "_text_model", return_value=("mock-fast", True)))
        self.exchange = self.enterContext(patch.object(models, "_exchange", return_value={
            "choices": [{"message": {"content": "ok"}}],
        }))

    def test_live_turn_protects_gaps_and_other_groups(self):
        with priority.realtime(postgres.HOME):
            self.assertEqual(models.complete([]), "ok")
            with priority.realtime(postgres.HOME):
                self.assertEqual(models.complete([]), "ok")
            def replay():
                with priority.realtime(self.tmp), autonomous.budget(.08):
                    models.complete([])
            with ThreadPoolExecutor(1) as pool:
                with self.assertRaises(TimeoutError):
                    pool.submit(replay).result(timeout=2)
        self.assertEqual(self.exchange.call_count, 2)
        self.assertEqual(models.complete([]), "ok")

    def test_one_background_post_then_live_then_next_background(self):
        started, release, live_waiting = Event(), Event(), Event()
        order = []
        def profile():
            with priority.admission():
                order.append("画像")
                started.set()
                release.wait(3)
        def evaluate():
            with priority.admission():
                order.append("评测")
        def chat():
            with autonomous.budget(15), priority.realtime(postgres.HOME, trace=trace):
                with priority.admission():
                    order.append("实时")
        original = priority._acquire
        def observe(file, mode, end):
            if mode == priority.fcntl.LOCK_SH:
                live_waiting.set()
            return original(file, mode, end)
        trace = Mock()
        with patch.object(priority, "_acquire", observe), ThreadPoolExecutor(3) as pool:
            first = pool.submit(profile)
            try:
                self.assertTrue(started.wait(1))
                second = pool.submit(evaluate)
                realtime = pool.submit(chat)
                self.assertTrue(live_waiting.wait(1))
            finally:
                release.set()
            for job in (first, second, realtime):
                job.result(timeout=2)
        self.assertEqual(order, ["画像", "实时", "评测"])

    def test_budget_and_exception_release_all_locks(self):
        with self.assertRaises(RuntimeError):
            with priority.realtime(postgres.HOME):
                raise RuntimeError
        with priority.admission(), autonomous.budget(.05):
            with self.assertRaises(TimeoutError):
                models.complete([])
            models._http(models.settings.CHAT_PORT, "models")
            models._http(models.settings.EMBED_PORT, "embeddings", {"model": models.EMBED_MODEL, "input": ["测试"]})
            models.vision([b"\xff\xd8\xff\xab\xff\xd9"])
        self.assertEqual(self.exchange.call_count, 3)
        self.exchange.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            models.complete([])
        self.exchange.side_effect = None
        with autonomous.budget(1):
            self.assertEqual(models.complete([]), "ok")

    def test_inaccessible_runtime_dir_degrades_gracefully_and_marks_live(self):
        # 模拟服务的 InaccessiblePaths=-/run/user（父目录 0000 触发 EACCES）
        sealed = self.tmp / "sealed"
        sealed.mkdir()
        child = sealed / "1000"
        child.mkdir()
        sealed.chmod(0o000)
        try:
            with patch.object(priority, "_runtime", child):
                self.assertFalse(priority._runtime_usable())
                self.assertFalse(priority._live.get())
                with priority.realtime(postgres.HOME):
                    self.assertTrue(priority._live.get())
                    self.assertEqual(models.complete([]), "ok")
                self.assertFalse(priority._live.get())
                with priority.admission():
                    self.assertEqual(models.complete([]), "ok")
        finally:
            sealed.chmod(0o700)
