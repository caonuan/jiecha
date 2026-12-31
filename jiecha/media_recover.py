"""按已采集事件的大小和 SHA-256 从指定目录找回媒体原件。默认仅统计。"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import time

from . import inbox, media, media_store, postgres


def recover(home, cache, *, apply=False, retry=False):
    cache = Path(cache)
    if cache.is_symlink() or not cache.is_dir():
        raise ValueError("需要一个实际存在的媒体扫描目录")
    with inbox._open(home) as (db, state):
        if not state or not media.exists(db):
            raise RuntimeError("副号媒体库不可用")
        rows = db.execute("""SELECT scope,local_gid,event_id,kind,sha,bytes,status FROM desktop_media
                             WHERE status IN ('published','failed','unavailable')""").fetchall()
    wanted = {(r["bytes"], r["sha"]) for r in rows if r["sha"] and r["scope"] == inbox._scope(r["local_gid"])
              and not media_store.present(home, r["sha"], r["bytes"])}
    sizes = {s for s, _ in wanted if s and 0 < s <= 96 * 1024**2}
    matches = {}
    if sizes:
        for p in cache.rglob("*"):
            if (p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov"}
                    or not p.is_file() or p.is_symlink() or p.resolve() != p):
                continue
            size = p.stat().st_size
            if size not in sizes:
                continue
            with p.open("rb") as f:
                key = size, hashlib.file_digest(f, "sha256").hexdigest()
            if key in wanted:
                matches[key] = p
    stats = Counter(total=len(rows), matched=len(matches))
    if not apply:
        return stats
    backup = home / "backups" / ("secondary-before-media-" + str(time.time_ns()) + ".sqlite3")
    backup.parent.mkdir(mode=0o700, exist_ok=True)
    with closing(media.status_db(home)) as db, closing(sqlite3.connect(backup)) as out:
        db.backup(out)
    for (size, sha), path in matches.items():
        media_store.save(home, path, sha, size)
    pending = []
    for row in rows:
        scope, gid, event, kind, sha, size, status = row
        if scope != inbox._scope(gid) or not media_store.present(home, sha, size):
            continue
        stream, _ = media_store.open_original(home, sha, size, kind)
        stream.close()
        stats["saved"] += 1
        if retry and status == "failed":
            pending.append((scope, gid, event, sha))
    with closing(media.status_db(home)) as db, db:
        for args in pending:
            stats["retry"] += db.execute("""UPDATE desktop_media
                SET status='pending',attempts=0,due=0,detail=NULL
                WHERE scope=? AND local_gid=? AND event_id=? AND sha=? AND status='failed'""", args).rowcount
    return stats


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="待扫描的本地媒体目录")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    print(dict(recover(postgres.HOME, args.source,
                       apply=args.apply, retry=args.retry)))
