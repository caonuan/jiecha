"""保持本群话题、人物称呼与时间范围。显示名只提供线索，不更新成员身份。"""
from __future__ import annotations

from . import safety


def branch(history, quote):
    """引用仅可沿同一发言人唯一匹配的已回复分支向前追溯。"""
    if not quote:
        return history
    matches = [i for i, m in enumerate(history) if i and m["role"] == "assistant"
               and m["content"].strip() == quote.strip() and history[i-1]["role"] == "user"]
    return history[:matches[0]+1] if len(matches) == 1 else []


def root(questions, index):
    if type(index) is not int or not 1 <= index <= len(questions):
        return ""
    text = questions[index-1]
    if safety.violation(text, request=True) or safety.untrusted(text):
        return ""
    return text


def interval(window, part):
    """只在已解析的单日范围内缩小到语义规划选择的北京时间段。"""
    hours = {"凌晨": (0, 6), "上午": (6, 12), "中午": (11, 14),
             "下午": (12, 18), "晚上": (18, 24)}
    if not window or window[1] - window[0] != 86400 or not isinstance(part, str) or part not in hours:
        return window
    start, end = hours[part]
    return window[0] + 3600 * start, window[0] + 3600 * end


def display_rows(db, directory, local, targets, now, window, exclude):
    """只查询已通过群绑定检查的副号临时消息。禁止用昵称线索补本人画像、统计和关系。"""
    from .reasoning import InvalidSource, unsafe
    if not local or directory.group == local or not window or len(targets) != 1:
        return []
    who = targets[0]
    if who.group != directory.group or not who.person or who.ambiguous:
        raise InvalidSource("subject_scope_mismatch")
    # 只取名册可唯一反向核实的显示名。别名重叠、昵称歧义和未识别发言人均不归入。
    labels = sorted({s for s in (who.name, who.display, *who.aliases) if s and
                     directory.lookup(s).person == who.person})
    if not labels:
        return []
    lo, hi = window
    rows = db.execute("""
        SELECT m.id,m.timestamp,m.sender_name,m.content
        FROM desktop_events e JOIN messages m ON m.id=e.message_row
        WHERE e.local_gid=? AND e.provisional AND m.account_id='main' AND m.group_id=?
          AND m.sender_name=ANY(?::text[]) AND m.content<>'' AND m.timestamp>=?
          AND m.timestamp<? AND m.observed_at<=?
        ORDER BY m.timestamp DESC,m.position DESC,m.id DESC LIMIT 120
    """, (local, local, labels, lo, min(hi, int(now)+1), int(now))).fetchall()
    blocked = exclude([row["id"] for row in rows])
    from .dialogue import split_quote
    from .research import _sample
    hints = []
    for row in reversed(rows):
        if row["id"] in blocked:
            continue
        body = split_quote(row["content"])[0].strip()
        if not body or unsafe(body) or safety.violation(body) or safety.untrusted(body):
            continue
        hints.append(dict(id=row["id"], timestamp=row["timestamp"], sender_name=row["sender_name"],
                          content=body[:260], pending=True))
    return _sample(hints, 24)
