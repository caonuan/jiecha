"""同一本机账号下的文字推理让行。锁由内核回收，不写入群号、正文或凭据。"""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import http.client
import json
import os
from pathlib import Path
import threading
import time

from . import settings

_DEFAULT_RUNTIME = Path("/run/user") / str(os.getuid())
_runtime = _DEFAULT_RUNTIME
_live = ContextVar("jiecha_live_inference", default=False)
_SLOT_LOCK = threading.Lock()
_SLOT_CACHE: dict[str, object] = {"pinning": False, "at": 0.0}
_SLOT_TTL = 30.0


def _dual_slot() -> bool:
    """探测本机服务是否已开启双槽隔离（slot 0 实时 / slot 1 后台）；单测环境返回 False。"""
    from . import models

    if (not settings.SLOT_ENDPOINT or _runtime != _DEFAULT_RUNTIME
            or models._http is not models._REAL_HTTP
            or models._exchange is not models._REAL_EXCHANGE):
        return False
    now = time.monotonic()
    with _SLOT_LOCK:
        if now - float(_SLOT_CACHE["at"]) < _SLOT_TTL:
            return bool(_SLOT_CACHE["pinning"])
    pinning = False
    try:
        conn = http.client.HTTPConnection("127.0.0.1", settings.CHAT_PORT, timeout=0.5)
        try:
            conn.request("GET", settings.SLOT_ENDPOINT)
            resp = conn.getresponse()
            if resp.status == 200:
                data = json.loads(resp.read(8192))
                pinning = bool(data.get("slot_pinning")) and int(data.get("upstream_slots") or 0) >= 2
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        pinning = False
    with _SLOT_LOCK:
        _SLOT_CACHE["pinning"] = pinning
        _SLOT_CACHE["at"] = time.monotonic()
    return pinning


def _runtime_usable() -> bool:
    try:
        return _runtime.is_dir() and os.access(_runtime, os.W_OK | os.X_OK)
    except OSError:
        return False


def _lock(name):
    path = _runtime / (settings.LOCK_PREFIX + name + ".lock")
    return os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")


def _acquire(file, mode, end):
    """不把排队时间加到原截止时间上。"""
    while True:
        try:
            fcntl.flock(file, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            left = end - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(.05, left))


@contextmanager
def realtime(home, *, trace=None):
    from . import autonomous, postgres

    # 评测也会创建 Session 和 desktop 跟踪，只有生产监听目录才标记实时轮次。
    if home != postgres.HOME:
        yield
        return
    # 部分隔离沙箱屏蔽了 /run/user（InaccessiblePaths）：跳过文件锁，仍保留实时槽位标记。
    if not _runtime_usable():
        token = _live.set(True)
        try:
            yield
        finally:
            _live.reset(token)
        return
    with _lock("live") as live:
        fcntl.flock(live, fcntl.LOCK_SH)
        # 路由器已开启双槽隔离（slot 0 实时 / slot 1 后台）时，实时轮次零等待直通，不再阻塞等后台任务。
        if trace and not _dual_slot():
            start = time.monotonic()
            end = start + min(8, max(0, autonomous.timeout()-6))
            with _lock("background") as slot:
                drained = _acquire(slot, fcntl.LOCK_SH, end)
            ms = round((time.monotonic()-start)*1000)
            if ms >= 20:
                trace.step("model_wait", dict(duration=ms, drained=drained))
        token = _live.set(True)
        try:
            yield
        finally:
            _live.reset(token)


@contextmanager
def admission():
    """后台请求一次只进一个。单槽模式让行给实时轮次；双槽隔离模式仅后台间串行占 slot 1。"""
    from . import autonomous

    if _live.get() or not _runtime_usable():
        yield
        return
    end = time.monotonic() + autonomous.timeout()
    dual = _dual_slot()
    with _lock("background") as slot:
        if dual:
            if not _acquire(slot, fcntl.LOCK_EX, end):
                raise TimeoutError("后台推理排队超时")
            yield
            return
        while True:
            # 不能拿着后台锁等完整个实时轮次，实时轮次也要检查有无在途请求。
            with _lock("live") as live:
                if not _acquire(live, fcntl.LOCK_EX, end):
                    raise TimeoutError("等待实时回复完成超时")
                if _acquire(slot, fcntl.LOCK_EX, time.monotonic()):
                    break
            left = end-time.monotonic()
            if left <= 0:
                raise TimeoutError("后台推理排队超时")
            time.sleep(min(.05, left))
        yield
