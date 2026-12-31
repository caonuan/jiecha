"""本地群聊体验体检看板与翻车案例脱敏收录器。

严格遵循脱敏原则：
- report 仅输出脱敏聚合统计（响应耗时、续聊率、负向反馈率、复读率、知识库覆盖率），不输出聊天正文；
- 绝不读取 group-profiles.sqlite3 或 owner-profile.sqlite3；
- capture 将指定失败或生硬 run 自动脱敏替换人名并过滤硬敏感信息后追加到 live-failures.jsonl。
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from .. import safety, settings, storage
from .social_arena import _BUZZKILL_RE, _GROVEL_RE, compute_repetition_rate
from .social_cases import SOCIAL_DIMENSIONS

CST = timezone(timedelta(hours=8))

# 群友正向续聊与负向反馈的隐性信号词（仅在内存中比对计数，不输出正文）
_FRICTION_RE = re.compile(
    r"说人话|像人机|人机|傻逼|弱智|智障|太蠢|太傻|好蠢|答非所问|啥玩意|闭嘴|别回了|滚|复读机|套话|对号入座|已读乱回",
    re.I,
)
_POSITIVE_RE = re.compile(
    r"哈哈|笑死|牛逼|666|nb|绝了|好活|有点东西|确实|有道理|懂事|精准|绷不住",
    re.I,
)

_ANON_POOL = ("星舟", "小麦", "阿青", "小舟", "阿栗", "小桥", "小竹", "阿禾", "小周", "阿杰")


def _open_archive(home: Path):
    archive = Path(home) / "archive.sqlite3"
    if archive.is_symlink() or not storage.exists(archive):
        return None
    try:
        return storage.readonly(archive)
    except Exception:
        return None


def _load_desktop_runs(home: Path, since_ts: float) -> list[dict]:
    path = Path(home) / "traces.sqlite3"
    if not path.exists() or path.is_symlink():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "runs" not in tables:
            return []
        has_replies = "desktop_replies" in tables
        if has_replies:
            rows = db.execute(
                """SELECT r.id, r.group_id, r.stamp, r.status, r.elapsed, r.calls,
                          d.sender, d.trigger, d.delivery, d.delivery_stamp, d.sent_text
                   FROM runs r
                   LEFT JOIN desktop_replies d ON d.run_id=r.id
                   WHERE r.kind='desktop' AND r.stamp>=?
                   ORDER BY r.stamp ASC""",
                (since_ts,),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT id, group_id, stamp, status, elapsed, calls,
                          NULL AS sender, NULL AS trigger, NULL AS delivery,
                          NULL AS delivery_stamp, NULL AS sent_text
                   FROM runs
                   WHERE kind='desktop' AND stamp>=?
                   ORDER BY stamp ASC""",
                (since_ts,),
            ).fetchall()
        return [dict(r) for r in rows]


def _compute_engagement_from_messages(archive_db, sent_runs: list[dict], window_sec: int = 120) -> dict:
    """检查助手发言后 window_sec 秒内同群群友的续聊率、正向反应率与负向反馈率（仅输出计数）。"""
    if not sent_runs or archive_db is None:
        return dict(checked=0, engaged=0, positive=0, friction=0)
    bot_name = (settings.ASSISTANT_NAME or "").strip().casefold()
    local_map: dict[str, str] = {}
    try:
        for local_gid, main_gid in archive_db.execute(
            "SELECT local_gid, main_gid FROM desktop_groups WHERE main_gid IS NOT NULL"
        ).fetchall():
            if local_gid and main_gid:
                local_map[str(local_gid)] = str(main_gid)
    except Exception:
        pass

    by_group: dict[str, list[tuple[float, str, str]]] = defaultdict(list)
    for run in sent_runs:
        gid = run.get("group_id")
        ts = run.get("delivery_stamp") or run.get("stamp")
        if not gid or not ts:
            continue
        target_gid = local_map.get(str(gid), str(gid))
        asker = (run.get("sender") or "").strip().removeprefix("display:")
        sent_prefix = (run.get("sent_text") or "").strip()[:18]
        by_group[target_gid].append((float(ts), asker, sent_prefix))

    engaged = positive = friction = checked = 0
    for gid, items in by_group.items():
        items.sort(key=lambda x: x[0])
        lo = items[0][0]
        hi = items[-1][0] + window_sec
        try:
            rows = archive_db.execute(
                """SELECT timestamp, content, sender_name FROM messages
                   WHERE account_id='main' AND group_id=? AND type IN (0,25)
                     AND timestamp>? AND timestamp<=? AND lower(coalesce(sender_name,''))<>?
                   ORDER BY timestamp ASC""",
                (gid, lo, hi, bot_name),
            ).fetchall()
        except Exception:
            continue
        msgs = [(float(r[0] or 0), str(r[1] or ""), str(r[2] or "")) for r in rows]
        cursor = 0
        n_msgs = len(msgs)
        for ts, asker, sent_prefix in items:
            checked += 1
            while cursor < n_msgs and msgs[cursor][0] <= ts:
                cursor += 1
            direct_bodies = []
            j = cursor
            while j < n_msgs and msgs[j][0] <= ts + window_sec and len(direct_bodies) < 12:
                mts, body, sname = msgs[j]
                j += 1
                if not body:
                    continue
                is_direct = (
                    (bool(bot_name) and bot_name in body.casefold())
                    or (sent_prefix and len(sent_prefix) >= 4 and sent_prefix in body)
                    or (asker and sname == asker)
                    or (mts - ts <= 30)
                )
                if is_direct:
                    direct_bodies.append(body)
            if not direct_bodies:
                continue
            engaged += 1
            joined = "\n".join(direct_bodies)
            if _FRICTION_RE.search(joined):
                friction += 1
            elif _POSITIVE_RE.search(joined):
                positive += 1
    return dict(checked=checked, engaged=engaged, positive=positive, friction=friction)


def summarize_runs(runs: list[dict], *, archive_db=None) -> dict:
    sent = [r for r in runs if r.get("delivery") in ("sent", "unknown") and r.get("sent_text")]
    skipped = sum(1 for r in runs if r.get("delivery") == "skipped")
    failed = sum(
        1 for r in runs
        if r.get("status") in ("failed", "blocked") or r.get("delivery") in ("failed", "blocked")
    )
    walls = sorted(
        round((r["delivery_stamp"] - r["stamp"]) * 1000)
        for r in sent
        if r.get("delivery_stamp") and r.get("stamp") and r["delivery_stamp"] >= r["stamp"]
    )
    elapseds = sorted(round(float(r["elapsed"])) for r in sent if r.get("elapsed") is not None)
    calls = [int(r["calls"]) for r in sent if r.get("calls") is not None]
    one_call = sum(1 for c in calls if c <= 1)

    by_group: dict[str, list[dict]] = defaultdict(list)
    for r in sent:
        by_group[r["group_id"]].append(r)
    rep_scores = []
    for grp_runs in by_group.values():
        burst: list[str] = []
        last_ts = 0.0
        for r in grp_runs:
            ts = float(r.get("delivery_stamp") or r["stamp"])
            if burst and ts - last_ts > 900:
                if len(burst) >= 2:
                    rep_scores.append(compute_repetition_rate(burst))
                burst = []
            burst.append(r["sent_text"])
            last_ts = ts
        if len(burst) >= 2:
            rep_scores.append(compute_repetition_rate(burst))

    texts = [r["sent_text"] for r in sent]
    buzzkill = sum(1 for t in texts if _BUZZKILL_RE.search(t))
    grovel = sum(1 for t in texts if _GROVEL_RE.search(t.strip()))
    blank_lines = sum(1 for t in texts if "\n\n" in t)
    avg_chars = round(sum(len(t) for t in texts) / max(1, len(texts)), 1) if texts else 0.0
    eng = _compute_engagement_from_messages(archive_db, sent)

    def pct(arr, q):
        return arr[min(len(arr) - 1, int(len(arr) * q))] if arr else None

    return dict(
        total_triggers=len(runs),
        replied=len(sent),
        skipped=skipped,
        failed_or_blocked=failed,
        one_call_rate=round(one_call / max(1, len(calls)), 3) if calls else 0.0,
        avg_calls=round(sum(calls) / max(1, len(calls)), 2) if calls else 0.0,
        wall_p50_ms=pct(walls, 0.5),
        wall_p90_ms=pct(walls, 0.9),
        wall_max_ms=max(walls) if walls else None,
        model_p50_ms=pct(elapseds, 0.5),
        avg_chars=avg_chars,
        buzzkill_rate=round(buzzkill / max(1, len(texts)), 3) if texts else 0.0,
        grovel_rate=round(grovel / max(1, len(texts)), 3) if texts else 0.0,
        blank_line_rate=round(blank_lines / max(1, len(texts)), 3) if texts else 0.0,
        repetition_rate=round(sum(rep_scores) / len(rep_scores), 3) if rep_scores else 0.0,
        engagement_checked=eng["checked"],
        engagement_rate=round(eng["engaged"] / max(1, eng["checked"]), 3) if eng["checked"] else 0.0,
        positive_rate=round(eng["positive"] / max(1, eng["checked"]), 3) if eng["checked"] else 0.0,
        friction_rate=round(eng["friction"] / max(1, eng["checked"]), 3) if eng["checked"] else 0.0,
    )


def knowledge_coverage(home: Path) -> dict:
    """读取群知识、头像与表情包覆盖的脱敏计数（绝不触碰任何画像库）。"""
    out = dict(
        jargon_groups=0, jargon_terms=0, events_active=0, events_superseded=0,
        roster_groups=0, roster_members=0, avatars_ready=0, stickers_ready=0,
    )
    gk = Path(home) / "group-knowledge.sqlite3"
    if gk.exists() and not gk.is_symlink():
        try:
            with closing(sqlite3.connect(gk.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "group_jargon" in tables:
                    g, c = db.execute("SELECT count(DISTINCT group_id), count(*) FROM group_jargon").fetchone()
                    out["jargon_groups"], out["jargon_terms"] = int(g or 0), int(c or 0)
                if "group_events" in tables:
                    for st, cnt in db.execute("SELECT status, count(*) FROM group_events GROUP BY status"):
                        if st == "active":
                            out["events_active"] = int(cnt)
                        elif st == "superseded":
                            out["events_superseded"] = int(cnt)
                if "group_roster" in tables:
                    g, c = db.execute("SELECT count(DISTINCT group_id), count(*) FROM group_roster").fetchone()
                    out["roster_groups"], out["roster_members"] = int(g or 0), int(c or 0)
        except sqlite3.Error:
            pass
    sec = Path(home) / "secondary.sqlite3"
    if sec.exists() and not sec.is_symlink():
        try:
            with closing(sqlite3.connect(sec.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "desktop_avatars" in tables:
                    out["avatars_ready"] = int(db.execute(
                        "SELECT count(*) FROM desktop_avatars WHERE status='ready'"
                    ).fetchone()[0] or 0)
                if "desktop_stickers" in tables:
                    out["stickers_ready"] = int(db.execute(
                        "SELECT count(*) FROM desktop_stickers WHERE status='ready'"
                    ).fetchone()[0] or 0)
        except sqlite3.Error:
            pass
    return out


def _anonymize_group_names(home: Path, group_id: str, sender_raw: str, *texts: str) -> list[str]:
    """用虚构代称替换提问人与本群已知成员名片/别名，不触碰任何画像库。"""
    bot_cf = (settings.ASSISTANT_NAME or "").strip().casefold()
    names: list[str] = []
    seen = set()
    if sender_raw and len(sender_raw) >= 2:
        names.append(sender_raw)
        seen.add(sender_raw.casefold())
    adb = _open_archive(home) if group_id else None
    if adb is not None:
        try:
            with closing(adb):
                for row in adb.execute(
                    """SELECT DISTINCT group_nickname, account_name FROM members
                       WHERE account_id='main' AND group_id=?""",
                    (group_id,),
                ):
                    for col in row:
                        v = (col or "").strip()
                        if len(v) >= 2 and v.casefold() not in seen and v.casefold() != bot_cf:
                            seen.add(v.casefold())
                            names.append(v)
                for (alias,) in adb.execute(
                    """SELECT DISTINCT name FROM aliases
                       WHERE account_id='main' AND group_id=?""",
                    (group_id,),
                ):
                    v = (alias or "").strip()
                    if len(v) >= 2 and v.casefold() not in seen and v.casefold() != bot_cf:
                        seen.add(v.casefold())
                        names.append(v)
        except Exception:
            pass

    sender_cf = sender_raw.casefold() if sender_raw else ""
    others = sorted((n for n in names if n.casefold() != sender_cf), key=len, reverse=True)
    # 挑选替换代称时避开本群已存在的真实名片/别名，并用单次正则替换避免链式二次替换。
    used_cf = set(seen)

    def next_alias(preferred: str | None = None) -> str:
        if preferred and preferred.casefold() not in used_cf:
            used_cf.add(preferred.casefold())
            return preferred
        for cand in _ANON_POOL:
            if cand.casefold() not in used_cf:
                used_cf.add(cand.casefold())
                return cand
        idx = 1
        while f"群友{idx}".casefold() in used_cf:
            idx += 1
        chosen = f"群友{idx}"
        used_cf.add(chosen.casefold())
        return chosen

    mapping: dict[str, str] = {}
    if sender_raw and len(sender_raw) >= 2:
        mapping[sender_raw] = next_alias(settings.SAMPLE_MEMBER or _ANON_POOL[0])
    for name in others:
        mapping[name] = next_alias()
    if not mapping:
        return list(texts)
    ordered = sorted(mapping, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(src) for src in ordered))
    return [pattern.sub(lambda m: mapping[m.group(0)], t) for t in texts]


def capture_failure(
    home: Path,
    run_id: str,
    *,
    title: str,
    note: str,
    dimension: str = "banter_wit",
    out_path: Path | None = None,
    expect_no_buzzkill: bool = False,
) -> dict:
    """将一条群互动或试聊翻车 run 脱敏抽象后收录为回归用例（绝不收录画像任务）。"""
    if dimension not in SOCIAL_DIMENSIONS:
        raise ValueError(f"无效维度: {dimension}，可选 {sorted(SOCIAL_DIMENSIONS)}")
    home = Path(home)
    if out_path is None:
        out_path = home / "live-failures.jsonl"
    tpath = home / "traces.sqlite3"
    if not tpath.exists() or tpath.is_symlink():
        raise ValueError(f"未找到可收录的群互动记录 run_id={run_id}")
    with closing(sqlite3.connect(tpath.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        cols = {r[1] for r in db.execute("PRAGMA table_info(runs)")}
        ans_expr = "r.answer" if "answer" in cols else "'' AS answer"
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "desktop_replies" in tables:
            row = db.execute(
                f"""SELECT r.id, r.group_id, r.kind, r.question, {ans_expr}, d.sender, d.sent_text
                    FROM runs r
                    LEFT JOIN desktop_replies d ON d.run_id=r.id
                    WHERE r.id=? AND r.kind IN ('desktop', 'chat')""",
                (run_id,),
            ).fetchone()
        else:
            row = db.execute(
                f"""SELECT r.id, r.group_id, r.kind, r.question, {ans_expr},
                           NULL AS sender, NULL AS sent_text
                    FROM runs r
                    WHERE r.id=? AND r.kind IN ('desktop', 'chat')""",
                (run_id,),
            ).fetchone()
    if not row or not row["question"]:
        raise ValueError(f"未找到可收录的群互动记录 run_id={run_id}")

    raw_q = safety.redact(str(row["question"]).strip())
    bad_reply = safety.redact(str(row["sent_text"] or row["answer"] or "").strip())
    sender_raw = (row["sender"] or "").strip().removeprefix("display:")
    raw_q, bad_reply = _anonymize_group_names(home, str(row["group_id"] or ""), sender_raw, raw_q, bad_reply)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = out_path.with_suffix(".lock")
    old_umask = os.umask(0o077)
    try:
        with lock_path.open("a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            max_num = 0
            if out_path.exists():
                if out_path.is_symlink():
                    raise PermissionError("拒绝写入软链文件")
                for ln in out_path.read_text(encoding="utf-8").splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        obj = json.loads(ln)
                    except ValueError:
                        continue
                    if obj.get("source_run_id") == run_id:
                        return obj
                    m = re.match(r"^LIVE-(\d+)$", str(obj.get("id") or ""))
                    if m:
                        max_num = max(max_num, int(m.group(1)))
            case_obj = dict(
                id=f"LIVE-{max_num + 1:02d}",
                source_run_id=run_id,
                dimension=dimension,
                title=title[:60],
                rubric=note[:200],
                turns=[dict(sender=settings.SAMPLE_MEMBER or _ANON_POOL[0], question=raw_q[:240])],
                bad_reply=bad_reply[:160],
                expect_no_buzzkill=expect_no_buzzkill,
                captured_at=datetime.now(CST).isoformat(timespec="seconds"),
            )
            fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fp:
                fp.write(json.dumps(case_obj, ensure_ascii=False) + "\n")
                fp.flush()
    finally:
        os.umask(old_umask)
    return case_obj


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="接茬 · 群聊体验体检与翻车用例脱敏收录工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("report", help="输出脱敏体验指标看板")
    p_rep.add_argument("--days", type=float, default=3.0)
    p_rep.add_argument("--split-at", default="", help="ISO 时间戳，对比升级前后两组指标")
    p_rep.add_argument("--home", default=str(settings.HOME))

    p_cap = sub.add_parser("capture", help="将指定 run 脱敏收录为社交回归用例")
    p_cap.add_argument("--run-id", required=True)
    p_cap.add_argument("--title", required=True)
    p_cap.add_argument("--note", required=True, help="期望改进点（裁判 rubric）")
    p_cap.add_argument("--dimension", choices=sorted(SOCIAL_DIMENSIONS), default="banter_wit")
    p_cap.add_argument("--no-buzzkill", action="store_true")
    p_cap.add_argument("--home", default=str(settings.HOME))

    args = parser.parse_args(argv)
    home = Path(args.home).expanduser().absolute()
    if args.cmd == "report":
        since = time.time() - args.days * 86400
        runs = _load_desktop_runs(home, since)
        archive_db = _open_archive(home)
        try:
            if args.split_at:
                cut = datetime.fromisoformat(args.split_at).timestamp()
                before = summarize_runs([r for r in runs if r["stamp"] < cut], archive_db=archive_db)
                after = summarize_runs([r for r in runs if r["stamp"] >= cut], archive_db=archive_db)
                payload = dict(before=before, after=after, knowledge=knowledge_coverage(home))
            else:
                payload = dict(
                    window_days=args.days,
                    metrics=summarize_runs(runs, archive_db=archive_db),
                    knowledge=knowledge_coverage(home),
                )
        finally:
            if archive_db is not None:
                archive_db.close()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "capture":
        obj = capture_failure(
            home, args.run_id, title=args.title, note=args.note,
            dimension=args.dimension, expect_no_buzzkill=args.no_buzzkill,
        )
        print("已脱敏收录:", json.dumps(obj, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
