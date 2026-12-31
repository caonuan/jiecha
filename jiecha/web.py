"""接茬本地 Web 工作台后端服务（纯 Python 标准库，仅允许回环地址访问）。

安全边界：
- 仅允许绑定本机回环地址（127.0.0.1 / ::1 / localhost）；
- 校验 Host / Origin / Sec-Fetch-Site 与 X-Jiecha-Web 自定义请求头，防止跨站请求与 DNS 重绑定；
- 不向外输出调试堆栈、本地路径或聊天原文日志；
- 外部任务队列默认关闭，仅在 JIECHA_ENABLE_TASKS=1 时开放。
"""
from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import socket
import sys
from urllib.parse import unquote, urlsplit

from . import management, media_store, owner, profiles, settings, tasks
from .eval import portal as eval_portal

MANAGEMENT_ACTIONS = frozenset({
    "state", "chat", "history", "members", "profile", "generate", "save", "reset",
    "traces", "detail", "search", "context", "records", "original",
})
OWNER_ACTIONS = frozenset({
    "owner", "owner_init", "owner_save", "owner_restore", "owner_generate",
    "tone_preview", "tone_apply",
})
EVAL_ACTIONS = frozenset({
    "eval_telemetry", "eval_battles", "eval_battle_detail", "eval_battle_vote",
    "eval_capture", "eval_failures", "eval_failure_delete",
})
TASK_ACTIONS = frozenset({
    "tasks", "task_create", "task_approve", "task_reject", "task_redeliver",
    "task_asset", "task_history",
})
MEDIA_ACTIONS = frozenset({"original", "task_asset"})
MAX_BODY_BYTES = 131072
STATIC_CHUNK_BYTES = 256 * 1024

_EXTRA_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_UNBUILT_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>接茬 · 本地工作台</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
           background: #f4f6f9; color: #0f172a; margin: 0; padding: 40px 20px; }
    main { max-width: 640px; margin: 0 auto; background: #fff; border: 1px solid rgba(15,23,42,.1);
           border-radius: 14px; padding: 28px; box-shadow: 0 2px 8px rgba(15,23,42,.05); }
    h1 { margin: 0 0 12px; font-size: 22px; }
    p { line-height: 1.7; color: #475569; margin: 10px 0; }
    pre { background: #f8fafc; border: 1px solid rgba(15,23,42,.1); border-radius: 10px;
          padding: 14px; overflow-x: auto; font-size: 13px; color: #0f172a; }
  </style>
</head>
<body>
  <main>
    <h1>接茬本地 API 已就绪</h1>
    <p>当前尚未找到已构建的前端静态产物（<code>web/dist/index.html</code>）。你可以先构建前端再刷新本页，或使用 Vite 开发模式连接本后端：</p>
    <pre>cd web
npm install
npm run build</pre>
    <p>开发调试模式（前端默认运行在 <code>http://127.0.0.1:5173</code> 并自动代理 <code>/api</code> 到本服务）：</p>
    <pre>cd web
npm run dev</pre>
  </main>
</body>
</html>
"""


def _is_loopback_name(hostname: str) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_bind(host: str, port: int) -> tuple[str, int]:
    if not isinstance(host, str) or not _is_loopback_name(host):
        raise ValueError("本地 Web 服务仅允许绑定本机回环地址（127.0.0.1 / ::1 / localhost）")
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("本地 Web 服务端口必须在 0 到 65535 之间")
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned, port


def _check_host_header(raw_host: str | None) -> bool:
    if not raw_host:
        return False
    parsed = urlsplit("//" + raw_host.strip(), scheme="http")
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return _is_loopback_name(parsed.hostname or "")


def _check_origin_header(origin: str | None) -> bool:
    if not origin:
        return True
    parsed = urlsplit(origin.strip())
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return _is_loopback_name(parsed.hostname or "")


def _check_home(home: Path) -> None:
    if home.is_symlink() or not home.is_dir() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise PermissionError("数据目录须为当前用户独占且权限为 0700")


def _default_static_dir() -> Path | None:
    env_dir = os.getenv("JIECHA_WEB_DIST", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser().resolve()
        return p if p.is_dir() and not p.is_symlink() else None
    candidate = Path(__file__).resolve().parents[1] / "web" / "dist"
    if candidate.is_dir() and not candidate.is_symlink() and (candidate / "index.html").is_file():
        return candidate.resolve()
    return None


def dispatch(home: Path, action: str, data: dict, *, tasks_enabled: bool | None = None) -> tuple[int, dict, bool]:
    """分发本地 Web API 操作。返回 (http_status, body_dict, is_media_descriptor)。"""
    enabled_tasks = bool(settings.TASKS_ENABLED) if tasks_enabled is None else bool(tasks_enabled)
    try:
        _check_home(home)
        if action == "meta":
            if data:
                raise ValueError("unexpected_params")
            return 200, {
                "assistant_name": settings.ASSISTANT_NAME,
                "tasks_enabled": enabled_tasks,
                "video_enabled": bool(tasks.VIDEO_ENABLED),
            }, False
        if action in MANAGEMENT_ACTIONS:
            result = management.execute(home, action, data)
            return 200, result, action in MEDIA_ACTIONS
        if action in OWNER_ACTIONS:
            result = owner.execute(home, action, data)
            return 200, result, False
        if action in EVAL_ACTIONS:
            result = eval_portal.execute(home, action, data)
            return 200, result, False
        if action in TASK_ACTIONS:
            if not enabled_tasks:
                return 403, {"message": "外部任务队列默认关闭，设置 JIECHA_ENABLE_TASKS=1 后可启用"}, False
            result = tasks.execute(home, action, data)
            return 200, result, action in MEDIA_ACTIONS
        return 404, {"message": "不存在此操作"}, False
    except tasks.VideoPaused as exc:
        return 400, {"message": str(exc)}, False
    except profiles.VersionConflict as exc:
        msg = str(exc).strip() or "版本已变化或预览已过期，请刷新后重试"
        return 409, {"message": msg}, False
    except PermissionError:
        return 403, {"message": "权限校验未通过，或记录不属于当前群"}, False
    except FileNotFoundError:
        return 404, {"message": "未找到对应的记录或资源"}, False
    except (ValueError, TypeError):
        if action == "tone_preview":
            return 400, {"message": "请使用独立话题预览口吻，不引用群聊历史或账号信息"}, False
        if action == "owner_init":
            return 400, {"message": "无法唯一绑定该成员，请先导入群记录或选择其他成员"}, False
        return 400, {"message": "请检查输入内容或当前群的可用记录"}, False
    except Exception:
        return 503, {"message": "本地服务暂不可用，请确认模型服务已启动或稍后重试"}, False


def _mime_for(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME:
        return _EXTRA_MIME[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _resolve_static(static_dir: Path, url_path: str) -> Path | None:
    rel = unquote(url_path).lstrip("/")
    if "\0" in rel:
        return None
    if not rel:
        rel = "index.html"
    parts = Path(rel).parts
    if any(p in ("..", ".") for p in parts):
        return None
    root = static_dir.resolve()
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved != root and root not in resolved.parents:
        return None
    if resolved.is_file() and not candidate.is_symlink():
        return resolved
    # SPA 前端路由回退到 index.html（静态资源缺失不回退）
    if "." not in Path(rel).name:
        index = root / "index.html"
        if index.is_file() and not index.is_symlink():
            return index.resolve()
    return None


class LocalWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, *, home: Path, static_dir: Path | None, tasks_enabled: bool | None):
        host, _ = server_address
        try:
            if ipaddress.ip_address(host).version == 6:
                self.address_family = socket.AF_INET6
        except ValueError:
            pass
        self.home = Path(home).expanduser().absolute()
        self.static_dir = static_dir.resolve() if static_dir else None
        self.tasks_enabled = tasks_enabled
        super().__init__(server_address, handler_cls)


class WebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: LocalWebServer

    def log_message(self, format, *args):
        return

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_bytes(self, status: int, data: bytes, content_type: str, *, cache_control: str) -> None:
        self.send_response(status)
        self._send_common_headers()
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_media(self, descriptor: dict) -> None:
        try:
            stream, mime = media_store.open_original(
                self.server.home, descriptor["sha"], descriptor["size"], descriptor["kind"],
            )
        except (KeyError, TypeError, OSError, ValueError):
            self._send_json(404, {"message": "原件不可用"})
            return
        with stream:
            self.send_response(200)
            self._send_common_headers()
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(descriptor["size"]))
            self.end_headers()
            while chunk := stream.read(STATIC_CHUNK_BYTES):
                self.wfile.write(chunk)

    def _guard_host(self) -> bool:
        if not _check_host_header(self.headers.get("Host")):
            self._send_json(403, {"message": "仅允许通过本机回环地址访问"})
            return False
        return True

    def _handle_static(self) -> None:
        if not self._guard_host():
            return
        path = urlsplit(self.path).path
        if path.startswith("/api/"):
            self._send_json(405, {"message": "API 接口仅接受 POST 请求"})
            return
        static_dir = self.server.static_dir
        if static_dir is None or not (static_dir / "index.html").is_file():
            self._send_bytes(200, _UNBUILT_HTML.encode("utf-8"), "text/html; charset=utf-8", cache_control="no-cache")
            return
        target = _resolve_static(static_dir, path)
        if target is None:
            self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8", cache_control="no-store")
            return
        data = target.read_bytes()
        rel = target.relative_to(static_dir.resolve()).as_posix()
        cache = "public, max-age=31536000, immutable" if rel.startswith("assets/") else "no-cache"
        self._send_bytes(200, data, _mime_for(target), cache_control=cache)

    def do_GET(self) -> None:
        self._handle_static()

    def do_HEAD(self) -> None:
        self._handle_static()

    def do_POST(self) -> None:
        if not self._guard_host():
            return
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            self._send_json(404, {"message": "不存在此接口"})
            return
        action = path[len("/api/"):]
        if "/" in action or not action:
            self._send_json(404, {"message": "不存在此操作"})
            return
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if (
            self.headers.get("X-Jiecha-Web") != "1"
            or not _check_origin_header(origin)
            or (fetch_site is not None and fetch_site not in ("same-origin", "same-site", "none"))
        ):
            self._send_json(403, {"message": "请从本机接茬工作台页面发起请求"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(400, {"message": "请求格式必须为 JSON"})
            return
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len or "0")
        except ValueError:
            self._send_json(400, {"message": "请求大小无效"})
            return
        if not 0 < length <= MAX_BODY_BYTES:
            self._send_json(400, {"message": "请求体为空或超出限制"})
            return
        try:
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"message": "JSON 解析失败"})
            return
        if not isinstance(data, dict):
            self._send_json(400, {"message": "请求体必须为 JSON 对象"})
            return

        status, payload, is_media = dispatch(
            self.server.home, action, data, tasks_enabled=self.server.tasks_enabled,
        )
        if status == 200 and is_media:
            self._send_media(payload)
        else:
            self._send_json(status, payload)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self._send_common_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()


def create_server(
    home: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    static_dir: Path | None = None,
    tasks_enabled: bool | None = None,
) -> LocalWebServer:
    bind_host, bind_port = validate_bind(host, port)
    home = Path(home).expanduser().absolute()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_home(home)
    resolved_static: Path | None = None
    if static_dir is not None:
        raw_static = Path(static_dir).expanduser()
        if raw_static.is_symlink():
            raise ValueError("静态前端目录不能为软链")
        p = raw_static.resolve()
        if not p.is_dir():
            raise ValueError("静态前端目录不存在或无效")
        resolved_static = p
    else:
        resolved_static = _default_static_dir()
    return LocalWebServer(
        (bind_host, bind_port), WebHandler, home=home, static_dir=resolved_static, tasks_enabled=tasks_enabled,
    )


def serve(
    home: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    static_dir: Path | None = None,
) -> int:
    os.umask(0o077)
    server = create_server(home, host=host, port=port, static_dir=static_dir)
    actual_host, actual_port = server.server_address[:2]
    display_host = f"[{actual_host}]" if ":" in str(actual_host) else str(actual_host)
    scheme = "http"
    url = f"{scheme}://{display_host}:{actual_port}"
    mode = f"已挂载静态前端 {server.static_dir}" if server.static_dir else "未找到 web/dist，仅提供本地 API（可构建 web/ 或运行 Vite 开发模式）"
    print(f"接茬本地工作台已启动：{url}", file=sys.stderr, flush=True)
    print(f"数据目录：{server.home} · {mode}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0
