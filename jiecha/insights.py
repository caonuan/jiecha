"""单群确定性统计洞察（纯 SQLite SQL、零大模型依赖，严格限定单个群聊）。"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone

_CST = timezone(timedelta(hours=8))
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def analyze_group(
    conn,
    group_id: str,
    *,
    account_id: str = "main",
    since: int | None = None,
    until: int | None = None,
    top_n: int = 10,
) -> dict:
    """计算单个群聊的活跃概览、成员排行、24小时/星期分布及回复互动网络（谁最常接谁的茬）。"""
    if not account_id or not isinstance(group_id, str) or not group_id.strip():
        raise ValueError("查询范围无效")
    group_id = group_id.strip()
    top_n = max(1, min(int(top_n), 50))
    group_row = conn.execute(
        "SELECT group_name, kind FROM groups WHERE account_id=? AND group_id=?",
        (account_id, group_id),
    ).fetchone()
    if not group_row:
        raise ValueError("未找到指定群聊")
    if group_row["kind"] != "group":
        raise PermissionError("仅允许分析群聊记录")

    clauses = [
        "m.account_id=?",
        "m.group_id=?",
        "m.sender_id<>'UNKNOWN'",
        "substr(m.message_id,1,8)<>'desktop:'",
    ]
    params: list = [account_id, group_id]
    if since is not None:
        clauses.append("m.timestamp>=?")
        params.append(int(since))
    if until is not None:
        clauses.append("m.timestamp<?")
        params.append(int(until))
    where = " AND ".join(clauses)

    # 1. 成员统计排行
    member_rows = conn.execute(
        f"""SELECT m.sender_id,
                   COALESCE(p.person_id, 0) AS person_id,
                   MAX(CASE WHEN mem.group_nickname<>'' THEN mem.group_nickname
                            WHEN mem.account_name<>'' THEN mem.account_name
                            ELSE m.sender_name END) AS display_name,
                   COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE m.type IN (0, 25)) AS texts,
                   COUNT(*) FILTER (WHERE m.reply_to IS NOT NULL) AS replies,
                   COUNT(*) FILTER (WHERE m.content LIKE '[动画表情%' OR m.content='[表情]') AS stickers,
                   COUNT(*) FILTER (WHERE m.type IN (1, 3)) AS media,
                   ROUND(AVG(CASE WHEN m.type IN (0, 25) AND m.content<>'' THEN LENGTH(m.content) END), 1) AS avg_chars
            FROM messages m
            LEFT JOIN people p ON p.account_id=m.account_id AND p.sender_id=m.sender_id
            LEFT JOIN members mem ON mem.account_id=m.account_id AND mem.group_id=m.group_id AND mem.sender_id=m.sender_id
            WHERE {where}
            GROUP BY m.sender_id
            ORDER BY total DESC, m.sender_id ASC""",
        params,
    ).fetchall()

    total_messages = sum(int(r["total"]) for r in member_rows)
    total_texts = sum(int(r["texts"]) for r in member_rows)
    total_replies = sum(int(r["replies"]) for r in member_rows)
    total_stickers = sum(int(r["stickers"]) for r in member_rows)
    total_media = sum(int(r["media"]) for r in member_rows)

    name_by_sid = {r["sender_id"]: (r["display_name"] or r["sender_id"]) for r in member_rows}
    top_speakers = []
    for rank, row in enumerate(member_rows[:top_n], 1):
        cnt = int(row["total"])
        top_speakers.append({
            "rank": rank,
            "person_id": int(row["person_id"]) if row["person_id"] else None,
            "name": row["display_name"] or row["sender_id"],
            "messages": cnt,
            "share": f"{cnt / total_messages:.1%}" if total_messages else "0.0%",
            "texts": int(row["texts"]),
            "replies": int(row["replies"]),
            "stickers": int(row["stickers"]),
            "avg_chars": float(row["avg_chars"]) if row["avg_chars"] is not None else 0.0,
        })

    # 2. 时间分布（24 小时 + 周一至周日 + 活跃天数）
    hours = Counter()
    weekdays = Counter()
    active_days = set()
    first_ts: int | None = None
    last_ts: int | None = None
    for (ts,) in conn.execute(f"SELECT m.timestamp FROM messages m WHERE {where}", params):
        ts_int = int(ts)
        if first_ts is None or ts_int < first_ts:
            first_ts = ts_int
        if last_ts is None or ts_int > last_ts:
            last_ts = ts_int
        dt = datetime.fromtimestamp(ts_int, _CST)
        hours[dt.hour] += 1
        weekdays[dt.weekday()] += 1
        active_days.add(dt.date().isoformat())

    hourly = {f"{h:02d}": hours.get(h, 0) for h in range(24)}
    weekday_dist = {_WEEKDAYS[w]: weekdays.get(w, 0) for w in range(7)}
    peak_hour = f"{max(range(24), key=lambda h: hours.get(h, 0)):02d}:00" if total_messages else None
    peak_weekday = _WEEKDAYS[max(range(7), key=lambda w: weekdays.get(w, 0))] if total_messages else None

    # 3. 回复互动网络（谁最常引用/接谁的茬，仅限同群内非自回复）
    reply_clauses = [
        "r.account_id=?",
        "r.group_id=?",
        "r.reply_to IS NOT NULL",
        "r.sender_id<>'UNKNOWN'",
        "o.sender_id<>'UNKNOWN'",
        "r.sender_id<>o.sender_id",
        "substr(r.message_id,1,8)<>'desktop:'",
        "substr(o.message_id,1,8)<>'desktop:'",
    ]
    reply_params: list = [account_id, group_id]
    if since is not None:
        reply_clauses.append("r.timestamp>=?")
        reply_params.append(int(since))
    if until is not None:
        reply_clauses.append("r.timestamp<?")
        reply_params.append(int(until))
    reply_rows = conn.execute(
        f"""SELECT r.sender_id AS replier, o.sender_id AS target, COUNT(*) AS cnt
            FROM messages r
            JOIN messages o ON r.account_id=o.account_id
                           AND r.group_id=o.group_id
                           AND r.reply_to=o.message_id
            WHERE {' AND '.join(reply_clauses)}
            GROUP BY r.sender_id, o.sender_id
            ORDER BY cnt DESC, replier ASC, target ASC
            LIMIT ?""",
        (*reply_params, top_n),
    ).fetchall()
    reply_pairs = [
        {
            "from": name_by_sid.get(r["replier"], r["replier"]),
            "to": name_by_sid.get(r["target"], r["target"]),
            "count": int(r["cnt"]),
        }
        for r in reply_rows
    ]

    return {
        "group_id": group_id,
        "group_name": group_row["group_name"],
        "overview": {
            "total_messages": total_messages,
            "text_messages": total_texts,
            "reply_messages": total_replies,
            "sticker_messages": total_stickers,
            "media_messages": total_media,
            "active_members": len(member_rows),
            "active_days": len(active_days),
            "first_at": datetime.fromtimestamp(first_ts, _CST).date().isoformat() if first_ts is not None else None,
            "last_at": datetime.fromtimestamp(last_ts, _CST).date().isoformat() if last_ts is not None else None,
            "peak_hour": peak_hour,
            "peak_weekday": peak_weekday,
        },
        "top_speakers": top_speakers,
        "reply_pairs": reply_pairs,
        "hourly_distribution": hourly,
        "weekday_distribution": weekday_dist,
    }
