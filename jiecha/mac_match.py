"""只在已绑定群内，用实际媒体复核副号临时行。没有可靠文件证据就保留两条。"""
from __future__ import annotations

import functools
from contextlib import closing
import re
import statistics
import subprocess
from collections import Counter

from . import inbox, media_decode, media_store


@functools.lru_cache(maxsize=128)
def sample(home, sha, size):
    with media_store.verified(home, sha, size) as stream:
        data = stream.read()
    cmd = media_decode.wrap_sandbox([
        media_decode.resolve_binary("ffmpeg"),
        "-nostdin", "-hide_banner", "-v", "info", "-protocol_whitelist", "pipe", "-threads", "1",
        "-filter_threads", "1", "-f", "image2pipe", "-i", "pipe:0", "-frames:v", "1",
        "-vf", "showinfo,scale=96:96:flags=area", "-pix_fmt", "rgb24", "-threads", "1",
        "-f", "rawvideo", "pipe:1",
    ], mem_bytes=2147483648, cpu_seconds=10)
    proc = subprocess.run(cmd, input=data, capture_output=True, check=True, timeout=12)
    size = re.search(rb"Parsed_showinfo[^\n]*? s:(\d+)x(\d+) ", proc.stderr)
    if not size or len(proc.stdout) != 96*96*3:
        raise ValueError
    return proc.stdout, tuple(map(int, size.groups()))


def same(home, kind, left, right, *, for_reuse=False):
    if left == right:
        return bool(left[0] and media_store.present(home, *left))
    if kind != "image" or not left[0] or not right[0]:
        return False
    try:
        (a, desktop), (b, main) = sample(home,*left), sample(home,*right)
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    # 部分转码或偶数对齐可能将奇数边补齐 1 像素；明显更高清的原件需要重新识别。
    if for_reuse and any(y > x+1 for x,y in zip(desktop,main)):
        return False
    w,h = desktop
    W,H = main
    if abs(w*H-W*h) > max(w,h,W,H)*2:
        return False
    return similar(a, b)


def similar(a, b):
    if not a or len(a) != len(b) or min(statistics.pstdev(a), statistics.pstdev(b)) < 10:
        return False
    # 限制整体误差和明显变化的像素，避免把改了几个字的相似截图当成同一张。
    diff = [abs(x-y) for x,y in zip(a,b)]
    return sum(diff) <= len(diff)*1.8 and sum(d>25 for d in diff) <= len(diff)*0.002


def unique(pairs):
    left = Counter(p[0] for p in pairs)
    right = Counter(p[1] for p in pairs)
    return [p for p in pairs if left[p[0]] == right[p[1]] == 1]


def matches(home, db, side, queue, local, group):
    rows = db.execute("""SELECT p.id,m.id,e.event_id,m.message_id,p.type,p.content,p.timestamp,m.timestamp
        FROM desktop_events e JOIN desktop_groups d USING(local_gid)
        JOIN messages p ON p.id=e.message_row AND p.group_id=d.main_gid AND p.account_id='main'
        JOIN messages m ON m.account_id='main' AND m.group_id=p.group_id AND m.type=p.type
          AND m.timestamp BETWEEN p.timestamp-45 AND p.timestamp+45
        WHERE e.local_gid=? AND d.main_gid=? AND e.provisional AND p.type IN (1,3)
          AND left(p.message_id,8)='desktop:' AND left(m.message_id,8)<>'desktop:'
          AND NOT EXISTS (SELECT 1 FROM desktop_events used WHERE used.message_row=m.id)""",
        (local,group)).fetchall()
    pairs = []
    for pid,mid,event,server,typ,body,pts,mts in rows:
        kind = "image" if typ==1 else "video"
        desktop = queue.execute("""SELECT sha,bytes FROM desktop_media WHERE scope=? AND local_gid=?
            AND event_id=? AND kind=? AND sha IS NOT NULL""", (inbox._scope(local),local,event,kind)).fetchone()
        mac = side.execute("""SELECT coalesce(p.sha,a.sha),coalesce(p.size,a.size) FROM assets a
            LEFT JOIN previews p ON p.original=a.sha WHERE gid=? AND mid=? AND kind=? AND variant='full'""",
            (group,server,kind)).fetchone()
        if not desktop or not mac:
            continue
        if abs(pts-mts)>12 and desktop[0]!=mac[0]:
            continue
        if same(home,kind,tuple(desktop),tuple(mac)):
            pairs.append((pid,mid,body,abs(pts-mts)))
    return unique(pairs)


def reconcile(home, side, queue, local, group, refresh):
    """先在锁外比较，再在写锁内重新验证，防止认领已被其他进程对账的行。"""
    from . import indexer, postgres, relay

    with closing(postgres.Archive(readonly=True)) as db:
        candidates = matches(home, db, side, queue, local, group)
    if not candidates:
        return 0
    with indexer.writer_lock(home, wait=True, timeout=8), closing(postgres.Archive()) as db, db:
        pairs = [p for p in matches(home, db, side, queue, local, group) if p in candidates]
        if not pairs:
            return 0
        # 仅把已通过副号发布检查的说明附到正式占位行，未知正文由主号识别。
        from .mac_ai import safe
        changed = set()
        for pid, mid, body, _ in pairs:
            changed.add(pid)
            if body and (safe("image",body) or safe("video",body)):
                if db.execute("""UPDATE messages SET content=? WHERE account_id='main' AND group_id=? AND id=?
                              AND content IN ('','[图片]','[视频]')""",(body,group,mid)).rowcount:
                    changed.add(mid)
        relay.claim_pairs(db, group, pairs)
        refresh(db,group,changed)
        return len(pairs)
