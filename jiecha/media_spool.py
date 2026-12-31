"""媒体/头像/表情包交接队列共享的临时文件校验、路径解析与过期清理工具。"""
from __future__ import annotations

import math
import os
from pathlib import Path
import re
import stat
import time

from .settings import SPOOL
_TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")
_SHA_RE = re.compile(r"^[a-f0-9]{64}$")


def valid_stamp(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 10.0 <= value <= 4102444800.0
    )


def check_file(f, *, max_bytes: int, label: str = "交接") -> None:
    if (
        not isinstance(f, dict)
        or not _TOKEN_RE.match(f.get("token", ""))
        or not _SHA_RE.match(f.get("sha", ""))
        or type(f.get("size")) is not int
        or not 0 < f["size"] <= max_bytes
    ):
        raise ValueError(f"{label}字段错误")


def path_for(spool, prefix: str, token: str) -> Path:
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        raise ValueError
    return Path(spool) / (prefix + token)


def unlink_spool(spool, prefix: str, token: str) -> None:
    if isinstance(token, str) and _TOKEN_RE.match(token):
        try:
            path_for(spool, prefix, token).unlink(missing_ok=True)
        except OSError:
            pass


def cleanup_prefix(spool, prefix: str, pending_tokens: set[str], *, max_age: float = 3600.0) -> None:
    cutoff = time.time() - max_age
    for item in Path(spool).glob(prefix + "*"):
        token = item.name.removeprefix(prefix)
        if token in pending_tokens or not _TOKEN_RE.match(token):
            continue
        try:
            st = item.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_mtime < cutoff:
                item.unlink()
        except FileNotFoundError:
            pass
