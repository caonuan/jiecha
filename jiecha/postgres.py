"""主归档 PostgreSQL 连接。测试目录和独立的运行状态库不经过此入口。"""
from __future__ import annotations

import re
from types import SimpleNamespace
import time
from collections import deque
from contextlib import contextmanager
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
import threading

from . import settings as _settings
from .settings import CONFIG, HOME, archive_backend, postgres_address, postgres_driver

DATABASE = getattr(_settings, "PG_DATABASE", "jiecha")
WRITER = getattr(_settings, "PG_WRITER", "jiecha_writer")
READER = getattr(_settings, "PG_READER", "jiecha_reader")
APP_NAME = getattr(_settings, "PG_APP_NAME", "jiecha")
SECRETS = HOME / "secrets.env"


def driver():
    return postgres_driver()


def active(path):
    if Path(path).absolute() != HOME / "archive.sqlite3":
        return False
    mode = archive_backend()
    if mode not in ("postgres", "sqlite"):
        raise RuntimeError("主归档后端配置不正确")
    return mode == "postgres"


def settings():
    host, port = postgres_address().rsplit(":", 1)
    return dict(host=host, port=int(port), connect_timeout=5,
                application_name=APP_NAME, autocommit=True)


_POOL_LOCK = threading.Lock()
_POOLS: dict[bool, deque[tuple[object, float]]] = {False: deque(), True: deque()}
_POOL_MAX = 4
_POOL_IDLE = 60.0
_CRED_CACHE: tuple[tuple[int, int], dict[str, str]] | None = None


def credentials():
    global _CRED_CACHE
    if SECRETS.is_symlink():
        raise PermissionError("微信数据库凭据权限异常")
    st = SECRETS.stat()
    if st.st_mode & 0o077:
        raise PermissionError("微信数据库凭据权限异常")
    sig = (st.st_mtime_ns, st.st_size)
    if _CRED_CACHE is not None and _CRED_CACHE[0] == sig:
        return _CRED_CACHE[1]
    creds = dict(line.split("=", 1) for line in SECRETS.read_text().splitlines())
    _CRED_CACHE = (sig, creds)
    return creds


@lru_cache(maxsize=512)
def _adapt_sql(sql: str) -> str:
    """只替换 SQL 单引号字符串字面量外部的 ? 占位符，防止字面量或正则内的 ? 破坏绑定。"""
    if "?" not in sql:
        return sql
    if "'" not in sql:
        return sql.replace("?", "%s")
    out = []
    in_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _acquire_raw(readonly: bool):
    now = time.monotonic()
    with _POOL_LOCK:
        pool = _POOLS[readonly]
        while pool:
            raw, returned_at = pool.pop()
            if now - returned_at > _POOL_IDLE or getattr(raw, "closed", True):
                try:
                    raw.close()
                except Exception:
                    pass
                continue
            try:
                if raw.info.transaction_status == driver().pq.TransactionStatus.IDLE:
                    return raw, True
            except Exception:
                pass
            try:
                raw.close()
            except Exception:
                pass
    role = READER if readonly else WRITER
    raw = driver().connect(dbname=DATABASE, user=role, password=credentials()[role],
                           row_factory=row_factory, **settings())
    raw.execute("SET search_path = pg_catalog, public")
    raw.execute("SET statement_timeout = '15s'" if readonly else "SET statement_timeout = '5min'")
    return raw, False


def _release_raw(raw, readonly: bool):
    if raw is None or getattr(raw, "closed", True):
        return
    try:
        if raw.info.transaction_status != driver().pq.TransactionStatus.IDLE:
            raw.rollback()
        if raw.info.transaction_status != driver().pq.TransactionStatus.IDLE:
            raw.close()
            return
    except Exception:
        try:
            raw.close()
        except Exception:
            pass
        return
    with _POOL_LOCK:
        pool = _POOLS[readonly]
        if len(pool) >= _POOL_MAX:
            old, _ = pool.popleft()
            try:
                old.close()
            except Exception:
                pass
        pool.append((raw, time.monotonic()))


# PostgreSQL text 不接受 U+0000。使用双写的转义前缀，使原文含前缀时也能还原；递归处理 list/text[]。
def encode(value):
    if isinstance(value, str):
        return value.replace("\ue000", "\ue000\ue000").replace("\0", "\ue0000")
    if isinstance(value, list):
        return [encode(v) for v in value]
    return value


def decode(value):
    if isinstance(value, str) and "\ue000" in value:
        return re.sub("\ue000([\ue0000])", lambda m: "\0" if m[1] == "0" else "\ue000", value)
    if isinstance(value, list):
        return [decode(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    return value


def row_factory(cursor):
    """兼容按字段名、列号、元组解包和 dict(row) 四种现有调用。"""
    names = tuple(c.name for c in cursor.description or ())
    positions = {name: i for i, name in enumerate(names)}

    class Row(tuple):
        def keys(self):
            return names

        def __getitem__(self, key):
            return tuple.__getitem__(self, positions[key] if isinstance(key, str) else key)

    return lambda values: Row(map(decode, values))


class Archive:
    def __init__(self, *, readonly=False):
        self._readonly = bool(readonly)
        self.raw, reused = _acquire_raw(self._readonly)
        self.deadline = None
        self._last_timeout_ms = None
        self._tx_stack = []
        self._broken = False
        if reused:
            # 复用连接时重置默认 statement_timeout，避免沿用上一次调用残留的短截止值。
            try:
                self.raw.execute("SET statement_timeout = '15s'" if self._readonly else "SET statement_timeout = '5min'")
            except Exception:
                try:
                    self.raw.close()
                except Exception:
                    pass
                self.raw, _ = _acquire_raw(self._readonly)

    @property
    def in_transaction(self):
        return self.raw.info.transaction_status != driver().pq.TransactionStatus.IDLE

    def _check_deadline(self):
        if self.deadline is not None:
            ms = min(15000, int((self.deadline - time.monotonic()) * 1000))
            if ms < 1:
                raise TimeoutError("本轮检索已超时")
            # 按阈值节流 SET statement_timeout，避免每次高频小查询都增加一次额外往返。
            last = getattr(self, "_last_timeout_ms", None)
            if last is None or ms < last - 250 or abs(ms - last) >= 500:
                self.raw.execute(f"SET statement_timeout = {ms}")
                self._last_timeout_ms = ms

    def execute(self, sql, params=()):
        self._check_deadline()
        if sql == "BEGIN":
            sql = "BEGIN ISOLATION LEVEL REPEATABLE READ"
        try:
            return self.raw.execute(_adapt_sql(sql), tuple(map(encode, params)), binary=True)
        except driver().errors.QueryCanceled as exc:
            raise TimeoutError("主库查询超时或已取消") from exc
        except driver().OperationalError:
            self._broken = True
            raise

    @contextmanager
    def vector_cursor(self, sql, params):
        """精确扫描时让服务端按 fetchmany 分批传输 bytea，避免全库向量同时驻留内存。"""
        self._check_deadline()
        try:
            with self.raw.transaction(), self.raw.cursor(name="jiecha_vectors", binary=True) as cursor:
                cursor.execute(_adapt_sql(sql), tuple(map(encode, params)))
                archive = self

                class _GuardedCursor:
                    def fetchmany(self, size=1024):
                        if archive.deadline is not None and time.monotonic() >= archive.deadline:
                            raise TimeoutError("本轮检索已超时")
                        try:
                            return cursor.fetchmany(size)
                        except driver().errors.QueryCanceled as exc:
                            raise TimeoutError("主库查询超时或已取消") from exc

                yield _GuardedCursor()
        except driver().errors.QueryCanceled as exc:
            raise TimeoutError("主库查询超时或已取消") from exc
        except driver().OperationalError:
            self._broken = True
            raise

    def executemany(self, sql, rows):
        self._check_deadline()
        adapted = _adapt_sql(sql)
        try:
            with self.raw.cursor() as cur:
                cur.executemany(adapted, (tuple(map(encode, row)) for row in rows))
                # 与 SQLite 调用约定一致，关闭游标后仍可读写入行数。
                return SimpleNamespace(rowcount=cur.rowcount)
        except driver().errors.QueryCanceled as exc:
            raise TimeoutError("主库查询超时或已取消") from exc
        except driver().OperationalError:
            self._broken = True
            raise

    def __enter__(self):
        stack = getattr(self, "_tx_stack", None)
        if stack is None:
            stack = []
            self._tx_stack = stack
        tx = self.raw.transaction()
        tx.__enter__()
        stack.append(tx)
        return self

    def __exit__(self, *args):
        tx = self._tx_stack.pop()
        if args[0] is not None:
            self._last_timeout_ms = None
        return tx.__exit__(*args)

    def rollback(self):
        self._last_timeout_ms = None
        self.raw.rollback()

    def close(self):
        raw = self.raw
        self.raw = None
        if raw is None:
            return
        if self._broken or self._tx_stack:
            try:
                raw.close()
            except Exception:
                pass
            return
        _release_raw(raw, self._readonly)
