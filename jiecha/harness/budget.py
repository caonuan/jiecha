"""每条原始请求共用额度，补充消息只替换问题，不刷新权限与用量。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from ..reasoning import Blocked

active = ContextVar("jiecha_turn_budget", default=None)


@dataclass
class Budget:
    calls: int = 0
    inputs: int = 0
    tools: int = 0
    decisions: int = 0
    revised: bool = False
    corrected: bool = False
    local: bool = False
    public: bool = False
    submitted: bool = False
    lookup: tuple = ()
    archive_end: float = 0
    end: float = 0

    def reserve(self, payload):
        # 请求发出前先扣，错误、空响应、缺少 usage 也不能获得免费重试。
        items = payload.get("input") or [m["content"] for m in payload.get("messages", ())]
        estimate = sum(len(str(item).encode()) for item in items) // 2 + 32
        if self.calls >= 18 or self.inputs + estimate > 60000:
            raise Blocked("budget")
        self.calls += 1
        self.inputs += estimate
        return estimate

    def available(self):
        return self.tools < 3 and self.calls < 14 and self.inputs < 45000 and self.decisions < 5


@contextmanager
def using(budget=None):
    current = active.get()
    value = current or budget or Budget()
    token = active.set(value)
    try:
        yield value
    finally:
        active.reset(token)
