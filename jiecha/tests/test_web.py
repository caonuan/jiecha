"""本地回环 Web 服务、效果体检/双盲投票接口与本人画像引导测试。"""
from __future__ import annotations

from contextlib import closing
import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from .. import cli, inbox, media, media_store, models, owner, storage, tracking, web
from ..eval import portal as eval_portal, social_arena, social_cases


class WebServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.home.chmod(0o700)
        example_dir = Path(cli.__file__).resolve().parents[1] / "examples/chatlab"
        cli.execute(cli.parser().parse_args(["--home", str(self.home), "import", str(example_dir)]))

    def _start_server(self, *, static_dir: Path | None = None, tasks_enabled: bool = False):
        server = web.create_server(
            self.home, host="127.0.0.1", port=0, static_dir=static_dir, tasks_enabled=tasks_enabled,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, server.server_address[1]

    def _request(self, port: int, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            req_headers = {"Host": f"127.0.0.1:{port}"}
            payload = None
            if body is not None:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req_headers["Content-Type"] = "application/json"
                req_headers["X-Jiecha-Web"] = "1"
            if headers:
                req_headers.update(headers)
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_validate_bind_is_loopback_only(self):
        for host in ("127.0.0.1", "::1", "localhost", "[::1]"):
            self.assertTrue(web.validate_bind(host, 8765))
        wildcard = ".".join(["0"] * 4)
        lan_ip = ".".join(["192", "0", "2", "1"])
        for bad_host in (wildcard, "::", lan_ip, "example.com", ""):
            with self.assertRaises(ValueError):
                web.validate_bind(bad_host, 8765)
        for bad_port in (-1, 65536):
            with self.assertRaises(ValueError):
                web.validate_bind("127.0.0.1", bad_port)

    def test_security_guards_and_core_api(self):
        _, port = self._start_server(tasks_enabled=False)

        # 缺少自定义头
        status, _, _ = self._request(port, "POST", "/api/meta", {}, headers={"X-Jiecha-Web": ""})
        self.assertEqual(status, 403)

        # 非回环 Origin
        status, _, _ = self._request(
            port, "POST", "/api/meta", {}, headers={"Origin": "https://evil.example.org"},
        )
        self.assertEqual(status, 403)

        # cross-site Fetch Metadata
        status, _, _ = self._request(
            port, "POST", "/api/meta", {}, headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)

        # DNS rebinding Host 头
        status, _, _ = self._request(
            port, "POST", "/api/meta", {}, headers={"Host": "rebind.example.org:8765"},
        )
        self.assertEqual(status, 403)

        # 正常请求 meta 与 state
        status, hdrs, raw = self._request(port, "POST", "/api/meta", {})
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "private, no-store")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        meta = json.loads(raw)
        self.assertEqual(meta["assistant_name"], "接茬")
        self.assertFalse(meta["tasks_enabled"])

        status, _, raw = self._request(port, "POST", "/api/state", {})
        self.assertEqual(status, 200)
        state = json.loads(raw)
        self.assertEqual(len(state["groups"]), 1)
        self.assertEqual(state["groups"][0]["id"], "demo")

        # 聊天记录浏览
        status, _, raw = self._request(
            port, "POST", "/api/records",
            {"group": "*", "source": "all", "kind": "all", "query": "", "since": 0, "until": 0, "cursor": None},
        )
        self.assertEqual(status, 200)
        records = json.loads(raw)
        self.assertEqual(len(records["items"]), 2)

        # 默认关闭外部任务队列
        status, _, _ = self._request(port, "POST", "/api/tasks", {"page": 0, "pending": False})
        self.assertEqual(status, 403)

    def test_owner_uninitialized_tone_and_init(self):
        _, port = self._start_server()

        # 未初始化时也能返回候选成员和当前口吻，不报错
        status, _, raw = self._request(port, "POST", "/api/owner", {})
        self.assertEqual(status, 200)
        info = json.loads(raw)
        self.assertFalse(info["initialized"])
        labels = [c["label"] for c in info["candidates"]]
        self.assertIn("小麦", labels)
        self.assertIn("阿青", labels)

        # 未初始化画像前也可预览并应用助手口吻
        with patch.object(owner, "_tone_preview_run", return_value="能用就不急着换。"):
            status, _, raw = self._request(
                port, "POST", "/api/tone_preview",
                {"version": info["tone"]["version"], "text": "简短直接，少用感叹号。", "question": "要换新设备吗？"},
            )
        self.assertEqual(status, 200)
        preview = json.loads(raw)
        self.assertEqual(preview["answer"], "能用就不急着换。")

        status, _, raw = self._request(
            port, "POST", "/api/tone_apply",
            {"version": info["tone"]["version"], "text": "简短直接，少用感叹号。", "preview": preview["preview"]},
        )
        self.assertEqual(status, 200)
        applied = json.loads(raw)
        self.assertEqual(applied["version"], 1)
        self.assertEqual(applied["text"], "简短直接，少用感叹号。")

        # 通过 owner_init 初始化本人画像
        status, _, raw = self._request(port, "POST", "/api/owner_init", {"label": "小麦"})
        self.assertEqual(status, 200)
        inited = json.loads(raw)
        self.assertTrue(inited["initialized"])
        self.assertEqual(inited["label"], "小麦")
        self.assertEqual(inited["version"], 1)

        # 重复初始化返回 409
        status, _, _ = self._request(port, "POST", "/api/owner_init", {"label": "小麦"})
        self.assertEqual(status, 409)

    def test_tasks_enabled_flow(self):
        _, port = self._start_server(tasks_enabled=True)
        status, _, raw = self._request(
            port, "POST", "/api/task_create",
            {"kind": "text", "prompt": "批量写三个活动方案", "parent": None, "group": None, "message": None},
        )
        self.assertEqual(status, 200)
        created = json.loads(raw)
        self.assertEqual(created["state"], "pending")

        status, _, raw = self._request(port, "POST", "/api/tasks", {"page": 0, "pending": True})
        self.assertEqual(status, 200)
        listing = json.loads(raw)
        self.assertEqual(listing["pending"], 1)

        status, _, raw = self._request(port, "POST", "/api/task_approve", {"id": created["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["state"], "queued")

    def test_eval_portal_double_blind_and_capture(self):
        # 1) 构造一场离线双盲对局放到 $JIECHA_HOME/eval-arena/demo-battle
        case, = social_cases.select_cases(case_ids=["BW-01"])
        arena_root = self.home / "eval-arena"
        arena_root.mkdir()
        run_a = arena_root / "_run_a"
        run_b = arena_root / "_run_b"
        for folder, label, text in ((run_a, "v1", "先给小麦颁个吃面奖"), (run_b, "v2", "第一名肯定归小麦和他的面馆")):
            folder.mkdir()
            rec = social_arena.run_single_case(case, mock_reply=lambda *args, t=text: t)
            summary = social_arena.summarize_arena_run([rec], label=label, model_name="local", commit="abc")
            (folder / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
            (folder / "transcripts.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
        battle_dir = arena_root / "demo-battle"
        social_arena.battle_runs(
            run_a, run_b, out_dir=battle_dir, judge_fn=lambda _: '{"winner":"B","reason":"更贴梗"}',
        )

        # 2) 写入一条试聊 trace 用于脱敏收录回归题
        synthetic_phone = "".join(("138", "0013", "8000"))
        with tracking.Trace(self.home, "demo", "chat", f"小麦和阿青明天几点在北门见？{synthetic_phone}", "a" * 32) as tr:
            tr.step("finish", {"text": "抱歉，小麦没有提供足够数据没法排。"})
        run_id = tr.id

        _, port = self._start_server()

        # 体检看板
        status, _, raw = self._request(port, "POST", "/api/eval_telemetry", {"days": 7})
        self.assertEqual(status, 200)
        tel = json.loads(raw)
        self.assertEqual(tel["battles_count"], 1)

        # 对局列表与盲测未揭晓状态（绝不泄露版本名与左右映射）
        status, _, raw = self._request(port, "POST", "/api/eval_battles", {})
        self.assertEqual(status, 200)
        self.assertEqual([b["id"] for b in json.loads(raw)["battles"]], ["demo-battle"])

        status, _, raw = self._request(port, "POST", "/api/eval_battle_detail", {"id": "demo-battle"})
        self.assertEqual(status, 200)
        detail = json.loads(raw)
        self.assertFalse(detail["revealed"])
        self.assertNotIn("label_a", detail)
        self.assertNotIn("left_side", detail["cards"][0])

        # 提交盲投后揭晓真相
        status, _, raw = self._request(
            port, "POST", "/api/eval_battle_vote", {"id": "demo-battle", "votes": {"BW-01": "L"}},
        )
        self.assertEqual(status, 200)
        revealed = json.loads(raw)
        self.assertTrue(revealed["revealed"])
        self.assertTrue(revealed["voted"])
        self.assertEqual(revealed["human"]["voted"], 1)
        self.assertIn("left_label", revealed["cards"][0])

        # 脱敏收录试聊翻车题（成员名与手机号均应被替换/脱敏）
        status, _, raw = self._request(
            port, "POST", "/api/eval_capture",
            {
                "run_id": run_id,
                "title": "回答太扫兴",
                "note": "应直接按群记录答出集合时间",
                "dimension": "banter_wit",
                "no_buzzkill": True,
            },
        )
        self.assertEqual(status, 200)
        cap = json.loads(raw)
        self.assertEqual(cap["id"], "LIVE-01")
        self.assertNotIn(synthetic_phone, json.dumps(cap, ensure_ascii=False))
        self.assertNotIn("小麦", cap["turns"][0]["question"])
        self.assertNotIn("阿青", cap["turns"][0]["question"])

        # 列表与删除
        status, _, raw = self._request(port, "POST", "/api/eval_failures", {})
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw)["items"]), 1)

        status, _, raw = self._request(port, "POST", "/api/eval_failure_delete", {"id": "LIVE-01"})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["removed"])

    def test_static_serving_spa_fallback_and_media_stream(self):
        # 静态目录托管与 SPA 回退
        dist_dir = self.home / "dist"
        (dist_dir / "assets").mkdir(parents=True)
        (dist_dir / "index.html").write_text("<html><body>jiecha-spa</body></html>", encoding="utf-8")
        (dist_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

        _, port = self._start_server(static_dir=dist_dir)
        status, _, raw = self._request(port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"jiecha-spa", raw)

        status, _, raw = self._request(port, "GET", "/records")
        self.assertEqual(status, 200)
        self.assertIn(b"jiecha-spa", raw)

        status, hdrs, raw = self._request(port, "GET", "/assets/app.js")
        self.assertEqual(status, 200)
        self.assertIn("immutable", hdrs.get("Cache-Control", ""))
        self.assertIn(b"console.log", raw)

        # 路径穿越必须拒绝
        status, _, _ = self._request(port, "GET", "/../archive.sqlite3")
        self.assertEqual(status, 404)

        # 原件媒体流校验安全头
        raw_img = b"\xff\xd8\xffsample-jpeg-bytes"
        digest = hashlib.sha256(raw_img).hexdigest()
        src = self.home / "sample.jpg"
        src.write_bytes(raw_img)
        media_store.save(self.home, src, digest, len(raw_img))
        with closing(storage.connect(self.home / "archive.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS desktop_groups(local_gid TEXT PRIMARY KEY,main_gid TEXT);
                CREATE TABLE IF NOT EXISTS desktop_events(local_gid TEXT,event_id TEXT,message_row INTEGER UNIQUE,provisional INTEGER);
                INSERT INTO messages VALUES(99,'main','demo','m99','demo-a','小麦','小麦','',1760000099,1,'[图片]',NULL,1,0);
                INSERT INTO desktop_groups VALUES('local-demo','demo');
                INSERT INTO desktop_events VALUES('local-demo','ev99',99,1);
            """)
        with closing(sqlite3.connect(self.home / "secondary.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS desktop_listener(gid TEXT,title TEXT,gaps INTEGER,checked INTEGER);
                INSERT INTO desktop_listener VALUES('demo','周末徒步队',0,1760000100);
            """ + media.SCHEMA)
            db.execute(
                """INSERT INTO desktop_media(scope,event_id,local_gid,kind,token,status,created,due,sha,bytes)
                   VALUES(?,'ev99','local-demo','image','tok','published',0,0,?,?)""",
                (inbox._scope("local-demo"), digest, len(raw_img)),
            )

        status, hdrs, body = self._request(port, "POST", "/api/original", {"group": "demo", "id": 99})
        self.assertEqual(status, 200)
        self.assertEqual(body, raw_img)
        self.assertEqual(hdrs.get("Content-Type"), "image/jpeg")
        self.assertEqual(hdrs.get("Content-Security-Policy"), "default-src 'none'; sandbox")

        # 确认 eval_portal 直接调用也会拒绝非 0700 目录
        bad_home = self.home / "world-readable"
        bad_home.mkdir()
        bad_home.chmod(0o755)
        with self.assertRaises(PermissionError):
            eval_portal.execute(bad_home, "eval_battles", {})
