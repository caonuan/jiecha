"""本地原件库。只接受完成文件校验的副号交接件，浏览器不能提供文件路径。"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path


def _path(home: Path, sha: str, create=False):
    if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError
    for folder in (home, home / "media", home / "media" / sha[:2]):
        if create and folder != home:
            folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
    return folder / sha


def _check(info, size):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_nlink != 1 or type(size) is not int or not 0 < size <= 96 * 1024**2
            or info.st_size != size):
        raise PermissionError


def present(home, sha, size):
    if not sha:
        return False
    try:
        _check(_path(home, sha).lstat(), size)
        return True
    except (ValueError, OSError):
        return False


def _digest(file, size, dest=None):
    digest = hashlib.sha256()
    while chunk := file.read(1024 * 1024):
        if file.tell() > size:
            raise ValueError
        digest.update(chunk)
        if dest:
            dest.write(chunk)
    if file.tell() != size:
        raise ValueError
    return digest.hexdigest()


def verified(home, sha, size):
    path = _path(home, sha)
    handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    try:
        _check(os.fstat(handle.fileno()), size)
        if _digest(handle, size) != sha:
            raise ValueError
        handle.seek(0)
        return handle
    except BaseException:
        handle.close()
        raise


def save(home, source, sha, size):
    """同一文件只存一份。原子提交前完成摘要校验，空间不足时由调用方保留交接件。"""
    path = _path(home, sha, create=True)
    if present(home, sha, size):
        with verified(home, sha, size):
            return
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < size <= 96 * 1024**2 or info.st_size != size:
            raise ValueError
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            temp = Path(out.name)
            try:
                if _digest(src, size, out) != sha:
                    raise ValueError
                out.flush()
                os.fsync(out.fileno())
                os.replace(temp, path)
                fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temp.unlink(missing_ok=True)


def open_original(home, sha, size, kind):
    handle = verified(home, sha, size)
    try:
        head = handle.read(16)
        handle.seek(0)
        if kind == "image":
            if head.startswith(b"\xff\xd8\xff"):
                return handle, "image/jpeg"
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return handle, "image/png"
            if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
                return handle, "image/webp"
        if kind == "video" and head[4:8] == b"ftyp":
            return handle, "video/quicktime" if head[8:12] == b"qt  " else "video/mp4"
        raise ValueError
    except BaseException:
        handle.close()
        raise
