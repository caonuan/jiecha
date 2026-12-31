"""群助手和桌面之间的窄接口。桌面没有搜索、模型或管理指令入口。"""
from __future__ import annotations

import json
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


def mention_body(text: str, nickname: str) -> str | None:
    """仅匹配实机观察到的前缀和 U+2005。纯文字可仿造，不能据此认定定向提及。"""
    if (not isinstance(nickname, str) or not nickname.strip() or nickname != nickname.strip()
            or nickname.casefold() in {"所有人", "all"} or "@" in nickname
            or "\u2005" in nickname or "\n" in nickname):
        return None
    prefix = "@" + nickname + "\u2005"
    if not text.startswith(prefix):
        return None
    body = text[len(prefix):].strip()
    return body if body and "@" not in body else None


@dataclass(frozen=True)
class Incoming:
    event_id: str
    group_id: str
    account_id: str
    sender_id: str
    text: str
    timestamp: float
    mention_ids: tuple[str, ...] = ()
    live: bool = False
    verified: bool = False


class Transport(Protocol):
    account_id: str
    simulated: bool
    verifies_mentions: bool

    def send(self, group_id: str, title: str, text: str, expires: float) -> str: ...
    def poll(self, group_id: str, title: str) -> list[Incoming]: ...


class MockTransport:
    """仅保存在内存，不导入任何桌面库。"""

    simulated = True
    verifies_mentions = True

    def __init__(self, account_id: str):
        self.account_id = account_id
        self.sent: list[tuple[str, str]] = []
        self.inbox: list[Incoming] = []

    def send(self, group_id: str, title: str, text: str, expires: float) -> str:
        self.sent.append((group_id, text))
        return "simulated"

    def poll(self, group_id: str, title: str) -> list[Incoming]:
        events = [e for e in self.inbox if e.group_id == group_id]
        self.inbox = [e for e in self.inbox if e.group_id != group_id]
        return events


def packet(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode() + b"\n"


# 仅桌面明确在回车前停止、且界面有可能自行恢复的情况。无回执、断线、超时
# 都可能已经提交，不能据此再按回车。始终沿用原有投递占位和过期时间。
_TRANSIENT = frozenset({
    "before_focus", "focus", "guard", "paste", "editor_readback", "quote_required",
    "source_changed.direction_unknown", "source_changed.not_visible",
    "source_changed.neighbor_missing", "source_changed.id_and_time_label",
    "photo_source.direction_unknown",
})


def submit_reply(exchange, request, recheck):
    reply = exchange(request)
    retries = []
    # 文字回找只能进行一轮。即使还有投递时间，也不重复翻同一批历史消息。
    text = request["op"] == "send"
    reserve = 3 if text else 1
    for delay in ((.4,) if text else (.4, 1.2)):
        stage = reply.get("stage")
        if (reply.get("status") != "blocked" or stage not in _TRANSIENT
                or any(reply.get(k) for k in ("event_id", "reply_to", "pending_echo", "pending_quote"))
                or time.time() + delay + reserve >= request["expires"]):
            break
        time.sleep(delay)
        if not recheck():
            reply = dict(status="blocked", stage="invalidated")
            break
        if time.time() + reserve >= request["expires"]:
            break
        retries.append(stage)
        print("投递前重试", request["op"], len(retries), stage, flush=True)
        reply = exchange(dict(request, retry=True))
    return dict(reply, retries=retries) if retries else reply


class DesktopTransport:
    """仅连接本地受限目录下的 Unix socket，无重试。"""

    simulated = False
    verifies_mentions = False

    def __init__(self, account_id: str, socket_path: str):
        self.account_id = account_id
        if not socket_path or not Path(socket_path).is_absolute():
            raise ValueError("desktop_socket 必须为绝对路径")
        self.path = socket_path

    def check(self, group_id: str, title: str):
        if self._call("check", group_id, title).get("status") != "ok":
            raise PermissionError("当前群与桌面绑定不符")

    def _call(self, op: str, group_id: str, title: str, **params) -> dict:
        if not Path(self.path).is_socket():
            raise ConnectionError("桌面桥未就绪")
        data = dict(op=op, account_id=self.account_id, group_id=group_id, title=title, **params)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(75)
            channel.connect(self.path)
            channel.sendall(packet(data))
            with channel.makefile("rb") as stream:
                reply = stream.readline(1024 * 1024)
        if not reply.endswith(b"\n"):
            raise ConnectionError("桌面桥响应不完整")
        return json.loads(reply)

    def send(self, group_id: str, title: str, text: str, expires: float) -> str:
        return self._call("send", group_id, title, text=text, expires=expires)["status"]

    def poll(self, group_id: str, title: str) -> list[Incoming]:
        result = self._call("poll", group_id, title)
        if result.get("status") != "ok":
            raise ConnectionError("请核对桌面当前账号、群名及窗口状态")
        return [
            Incoming(row["event_id"], group_id, self.account_id, row["sender_id"],
                     row["text"], row["timestamp"], live=True)
            for row in result["events"]
        ]
