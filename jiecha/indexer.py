"""串行更新本机索引，避免多个调度器同时占用模型。"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager, closing
from pathlib import Path

from . import models, qdrant, storage


@contextmanager
def writer_lock(home: Path, filename="writer.lock", *, wait=False, timeout: float | None = None):
    with (home / filename).open("a") as handle:
        if wait and timeout is None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        elif wait:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("已有同步或索引任务在运行") from None
                    time.sleep(0.1)
        else:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("已有同步或索引任务在运行") from None
        yield


def status(conn):
    stat = {}
    for table in ("groups", "people", "messages", "chunks"):
        stat[table] = conn.execute(
            f"SELECT count(*) FROM {table} WHERE account_id='main'").fetchone()[0]
    stat["speakers"] = conn.execute("""
        SELECT count(*) FROM people p WHERE p.account_id='main' AND EXISTS
        (SELECT 1 FROM messages m WHERE m.account_id=p.account_id AND m.sender_id=p.sender_id)
    """).fetchone()[0]
    # 先取已完成的片段编号，避免按片段指纹顺序随机读取大向量。
    stat["indexed"] = conn.execute("""
        SELECT count(*) FROM chunks c WHERE c.account_id='main'
        AND c.id IN (SELECT chunk_id FROM embeddings WHERE model=?)
    """, (models.EMBED_MODEL,)).fetchone()[0]
    stat["pending"] = stat["chunks"] - stat["indexed"]
    state = qdrant.state(conn)
    if state and state["enabled"]:
        stat["qdrant"] = dict(ready=bool(state["ready"]), verified=state["points"],
                              queued=conn.execute("SELECT count(*) FROM qdrant_pending").fetchone()[0])
    return stat


def run_index(home, limit=None, *, batch=16, incremental=False):
    from .search import index_embeddings
    home = Path(home)
    state_file = home / "index-status.json"
    last = 0

    def write_state(phase, n=0, total=0):
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(phase=phase, pid=os.getpid(), time=int(time.time()),
                                       done=n, planned=total)))
        tmp.replace(state_file)

    def progress(n, total):
        nonlocal last
        if time.monotonic() - last >= 15:
            write_state("running", n, total)
            last = time.monotonic()
        # 大批量补录期间也让新向量及时参与远端召回，限制本地待合并量。
        if n and n % 512 == 0 and n < total:
            state = qdrant.state(conn)
            if state and state["enabled"]:
                try:
                    with writer_lock(home):
                        qdrant.reconcile(conn)
                except RuntimeError:
                    # 导入占锁或服务暂不可用时保留队列，末批仍须成功核对。
                    pass

    def embed(texts):
        for i in range(4):
            try:
                return models.embed(texts)
            except (OSError, RuntimeError):
                if i == 3:
                    raise
                time.sleep(2 ** (i + 1))

    with writer_lock(home, "index.lock", wait=not incremental), closing(storage.connect(home / 'archive.sqlite3')) as conn:
        write_state("running")
        try:
            result = index_embeddings(conn, embed, batch_size=batch, limit=limit,
                                      progress=progress, model=models.EMBED_MODEL)
            state = qdrant.state(conn)
            if state and state["enabled"]:
                with writer_lock(home, wait=True, timeout=15 if incremental else None):
                    result["qdrant"] = qdrant.flush(conn) if incremental else qdrant.reconcile(conn)
            write_state("finished", result["indexed"], result["total"])
            return result
        except BaseException:
            write_state("stopped")
            raise
