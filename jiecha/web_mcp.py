"""只连本机搜索服务的 Streamable HTTP MCP，只允许一次 search。"""

from __future__ import annotations

import http.client
import json
import re
import time

from . import settings
from .settings import SEARCH_FILE as _KEY_FILE, SEARCH_PORT, SEARCH_TOKEN_NAME
_VERSION = "2025-06-18"
_MAX_RESPONSE = 256 * 1024


def _token():
    for line in _KEY_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith(SEARCH_TOKEN_NAME + "="):
            value = line.partition("=")[2].strip().strip("'\"")
            if value and value.isascii() and value.isprintable() and " " not in value:
                return value
    raise ValueError("未配置搜索服务")


def _exchange(headers, deadline, method, params=None, seq=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    conn = http.client.HTTPConnection("127.0.0.1", SEARCH_PORT, timeout=remaining)
    try:
        body = None
        if method:
            request = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if seq is not None:
                request["id"] = seq
            body = json.dumps(request).encode()
        conn.request("POST" if method else "DELETE", "/mcp", body, headers)
        response = conn.getresponse()
        if response.status not in (200, 202, 204):
            raise ValueError("搜索服务不可用")
        if method == "initialize":
            session = response.getheader("Mcp-Session-Id")
            if session:
                if not re.fullmatch(r"[!-~]{1,256}", session):
                    raise ValueError("无效会话")
                headers["Mcp-Session-Id"] = session
        if seq is None:
            return
        mime = response.getheader("Content-Type", "").split(";")[0].strip()
        if mime not in ("application/json", "text/event-stream"):
            raise ValueError("无效响应类型")
        size = 0
        while size < _MAX_RESPONSE and time.monotonic() < deadline:
            line = (response.readline if mime == "text/event-stream" else response.read)(
                _MAX_RESPONSE + 1 - size
            )
            if not line:
                break
            size += len(line)
            if size > _MAX_RESPONSE:
                break
            if mime == "text/event-stream":
                if not line.startswith(b"data:"):
                    continue
                line = line[5:].strip()
            message = json.loads(line)
            if (
                not isinstance(message, dict)
                or message.get("jsonrpc") != "2.0"
                or type(message.get("id")) is not int
                or message["id"] != seq
                or "error" in message
                or not isinstance(message.get("result"), dict)
            ):
                raise ValueError("无效响应")
            return message["result"]
        raise ValueError("响应不完整")
    finally:
        conn.close()


def search(query, *, news=False, timeout=10):
    headers = {
        "Authorization": "Bearer " + _token(),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    deadline = time.monotonic() + min(timeout, 10)
    try:
        init = _exchange(
            headers,
            deadline,
            "initialize",
            {
                "protocolVersion": _VERSION,
                "capabilities": {},
                "clientInfo": {"name": getattr(settings, "SEARCH_CLIENT_NAME", "jiecha"), "version": "1.0"},
            },
            1,
        )
        if init.get("protocolVersion") != _VERSION or "tools" not in init.get("capabilities", {}):
            raise ValueError("服务版本不匹配")
        headers["MCP-Protocol-Version"] = _VERSION
        _exchange(headers, deadline, "notifications/initialized")
        args = {"query": query, "limit": 5}
        if news:
            args.update(topic="news", days=2, sort="date", strict_dates=True)
        result = _exchange(headers, deadline, "tools/call", {"name": "search", "arguments": args}, 2)
        if result.get("isError"):
            raise ValueError("搜索失败")
        data = result.get("structuredContent")
        if data is None:
            blocks = result.get("content")
            if (
                not isinstance(blocks, list)
                or len(blocks) != 1
                or not isinstance(blocks[0], dict)
                or blocks[0].get("type") != "text"
            ):
                raise ValueError("搜索结果格式错误")
            data = json.loads(blocks[0]["text"])
        if (
            not isinstance(data, dict)
            or data.get("query") != query
            or not isinstance(data.get("results"), list)
            or not isinstance(data.get("meta"), dict)
        ):
            raise ValueError("搜索结果不匹配")
        return data
    finally:
        if "Mcp-Session-Id" in headers:
            try:
                _exchange(headers, time.monotonic() + 0.5, None)
            except (OSError, ValueError, http.client.HTTPException):
                pass
