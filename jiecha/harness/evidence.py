"""请求内的群聊证据管理：保留物理群隔离与硬凭据过滤，不再阉割正常群聊内容。"""

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal

from .. import reasoning as r, safety, topics

_AMOUNT = re.compile(r"(?<![.\d-])(\d{1,8}(?:\.\d{1,2})?)\s*(?:元|块钱|块|圆)")
_HARD_SECRET = re.compile(r"密码本|验证码|登录密码|取款密码|身份证号")
_DAY_OFFSETS = {"前天": -2, "昨天": -1, "今天": 0, "明天": 1, "后天": 2}
_RELATIVE_DAY = re.compile("|".join(_DAY_OFFSETS))


def validate_scope(s, row):
    if (
        row.get("group_id", s.scope.group) != s.scope.group
        or row.get("account_id", "main") != "main"
        or row.get("kind") not in (None, "group", "profile", "summary")
    ):
        raise r.InvalidSource("evidence_scope")


def row_key(row):
    return (
        row.get("kind"),
        bool(row.get("pending")),
        row["id"],
        row["timestamp"],
        row["sender_name"],
        row["content"],
    )


def attribution(question):
    return bool(re.search("回的|回复|答应|回哪|回谁|在回|回应", question)
                and not re.search("后来|后续|最终|为什么|原因|最后|去没去", question))


def related(anchor, row, question):
    """保留用于 research._combine 的关联邻居判定，不再删除带预算/家庭词汇的正常群聊。"""
    text = row["content"]
    if _HARD_SECRET.search(text):
        return False
    if (
        row.get("id")
        and anchor.get("id")
        and (row.get("reply_id") == anchor["id"] or anchor.get("reply_id") == row["id"])
    ):
        return True
    if row.get("pending") or abs(row["timestamp"] - anchor["timestamp"]) > 900:
        return False
    if (
        anchor.get("author")
        and row.get("author") == anchor["author"]
        and 0 <= row["timestamp"] - anchor["timestamp"] <= 300
        and topics.phase(text) == "变更"
    ):
        return True
    common = set(topics.terms(text)) & set(topics.terms(anchor["content"] + " " + question))
    return bool(common - {"周末", "周六", "周日", "费用", "每人", "晚上", "上午", "下午", "预算", "多少", "一起", "有人", "这次"})


def scoped_rows(s, rows, op, anchor):
    question = s.turn.question + " " + s.scope.previous
    for original in rows:
        row = dict(original)
        validate_scope(s, row)
        neighbors = row.pop("neighbors", [])
        if anchor and anchor.get("person") and row.get("author") != anchor["person"]:
            continue
        if anchor and row.get("id") != anchor.get("id") and not related(anchor, row, question):
            continue
        yield row
        for other in neighbors:
            validate_scope(s, other)
            if row.get("person") and row["person"] != other.get("author"):
                continue
            if related(row, other, question):
                yield dict(other, neighbor=True, dated=row.get("dated", False), person=row.get("person"))


def _clean_profile_value(text):
    val = (text or "").strip()
    if not val or _HARD_SECRET.search(val) or r.unsafe(val) or safety.untrusted(val):
        return ""
    issue = safety.violation(val)
    if issue == "sensitive":
        val = safety.redact(val)
        if safety.violation(val):
            return ""
    elif issue:
        return ""
    return val


def _sanitize_profile_row(row):
    """对画像行按字段脱敏过滤，避免单个可脱敏字段或未展示依据把整份画像静默丢弃。"""
    for k in ("context", "sender_name"):
        v = row.get(k, "")
        if _HARD_SECRET.search(v) or r.unsafe(v) or safety.untrusted(v) or safety.violation(v):
            return None
    raw = row.get("content", "")
    try:
        doc = json.loads(raw)
    except (ValueError, TypeError):
        clean = _clean_profile_value(raw)
        return dict(row, content=clean) if clean else None
    if not isinstance(doc, dict):
        clean = _clean_profile_value(raw)
        return dict(row, content=clean) if clean else None
    cleaned = {}
    for k in ("name", "aliases", "messages"):
        if k in doc:
            cleaned[k] = doc[k]
    fields = doc.get("本群成员画像，推测仅供参考")
    if isinstance(fields, dict):
        clean_fields = {}
        for fk, fv in fields.items():
            if isinstance(fv, str):
                cv = _clean_profile_value(fv)
                if cv:
                    clean_fields[fk] = cv
        cleaned["本群成员画像，推测仅供参考"] = clean_fields
    note = doc.get("管理者备注")
    if isinstance(note, str):
        cn = _clean_profile_value(note)
        if cn:
            cleaned["管理者备注"] = cn
    claims = doc.get("背景逐句依据")
    if isinstance(claims, list):
        clean_claims = [c for c in claims if isinstance(c, str) and _clean_profile_value(c)]
        if clean_claims:
            cleaned["背景逐句依据"] = clean_claims
    return dict(row, content=json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")))


def record(s, rows, op, anchor=None):
    clean = []
    for row in scoped_rows(s, rows, op, anchor):
        validate_scope(s, row)
        ts = row.get("timestamp")
        if ts is None and row.get("kind") != "profile":
            raise r.InvalidSource("evidence_time")
        if ts is not None and (
            ts > s.turn.now
            and row.get("kind") != "profile"
            or s.scope.window
            and not s.scope.window[0] <= ts < s.scope.window[1]
        ):
            raise r.InvalidSource("evidence_time")
        if row.get("kind") == "profile":
            if row.get("assistant"):
                continue
            sanitized = _sanitize_profile_row(row)
            if sanitized is None:
                continue
            clean.append(dict(sanitized, id=sanitized.get("id")))
            continue
        if _HARD_SECRET.search(row.get("content", "")):
            continue
        if row.get("assistant") or any(
            r.unsafe(row.get(k, ""))
            or safety.untrusted(row.get(k, ""))
            or safety.violation(row.get(k, ""))
            for k in ("content", "context", "sender_name")
        ):
            continue
        clean.append(dict(row, id=row.get("id")))
    clean = list(
        {
            row_key(row): row for row in sorted(clean, key=lambda x: bool(x.get("neighbor")), reverse=True)
        }.values()
    )
    if any(row.get("neighbor") for row in clean):
        clean.sort(key=lambda row: (row.get("timestamp") or 0, row.get("position", 0), row.get("id") or 0))
    if op == "recent":
        s.recent_count = len(clean)
        s.trace("recent", rows=clean, count=len(clean))
    else:
        s.trace(
            "search",
            operation=op,
            count=len(clean),
            rows=clean,
            evidence_ids=[i for row in clean for i in row.get("evidence_ids", [])],
        )
    added = []
    for row in clean:
        identity = row_key(row)
        existing = next((ref for ref, x in s.rows.items() if row_key(x) == identity), None)
        if existing and not row.get("context"):
            added.append(existing)
            continue
        ref = existing or f"e{len(s.rows) + 1}"
        s.rows[ref] = row
        added.append(ref)
    return added


def index_amounts(s, visible):
    """编入本轮可见原文中的金额，供 calculate 工具精确核算。"""
    s.values.clear()
    seen = set()
    for field in ("原文", "相邻对话"):
        for ref in s.rows:
            if ref not in visible:
                continue
            row = s.rows[ref]
            if row.get("kind") not in (None, "group") or row.get("pending") or row.get("media_generated"):
                continue
            for line in visible[ref].get(field, "").splitlines():
                if field == "相邻对话":
                    line = re.sub(r"^(?:【[^】]+】)?\d{4}-\d\d-\d\d \d\d:\d\d [^：\n]{1,128}：", "", line)
                line = line.strip()
                for match in _AMOUNT.finditer(line):
                    source = (line, match.start(), row.get("id") if field == "原文" else None)
                    if field == "相邻对话" and any(key[:2] == source[:2] for key in seen):
                        continue
                    if source in seen:
                        continue
                    seen.add(source)
                    key = s.amount_keys.setdefault((ref, field, source), f"v{len(s.amount_keys) + 1}")
                    s.values[key] = (ref, match[1], field)


def project(s):
    result = {}
    room = 11500
    ordered = list(reversed(s.rows.items()))
    if "覆盖范围" in s.data:
        first = {}
        for k, x in ordered:
            first[r._fmt(x["timestamp"])[:10]] = k
        ordered.sort(key=lambda item: item[0] not in first.values())
    for ref, row in ordered:
        item = r.prompt_message(row, s.turn.now)
        if row.get("pending"):
            item["用途"] = "同名线索"
        if len(s.rows) > 45 and row.get("kind") != "profile":
            item["原文"] = item["原文"][:140]
        cost = len(json.dumps(item, ensure_ascii=False))
        if cost <= room:
            result[ref] = item
            room -= cost
    ids = {
        s.rows[key]["id"]: key for key in result
        if s.rows[key].get("id") and not s.rows[key].get("kind") and not s.rows[key].get("pending")
    }
    for key, item in result.items():
        row = s.rows[key]
        if row.get("reply_id") in ids and not row.get("pending"):
            parent = ids[row["reply_id"]]
            item["引用编号"] = parent
            result[parent].setdefault("直接回复编号", []).append(key)
    index_amounts(s, result)
    return dict(
        sorted(result.items(), key=lambda item: (s.rows[item[0]]["timestamp"] or 0, int(item[0][1:])))
    )


def format_rows(s, refs, visible, *, max_chars=4500):
    """把检索结果整理成易读紧凑的对话行，省 token 且大幅提高模型理解度。"""
    lines = []
    used = 0
    d = s.scope.directory
    for ref in refs:
        item = visible.get(ref)
        if not item:
            continue
        row = s.rows[ref]
        if row.get("kind") == "profile":
            line = f"[{ref} 成员画像] {item['发言人']}: {item['原文']}"
        else:
            sender = item["发言人"]
            if d and (p := d.lookup(sender)).person and p.preferred and p.preferred != sender:
                sender = f"{p.preferred}({sender})"
            reply_tag = f" [回复{item['引用编号']}]" if item.get("引用编号") else ""
            line = f"[{ref}] {item['时间']} {sender}{reply_tag}: {item['原文']}"
            if item.get("相邻对话"):
                line += "\n  上下文: " + item["相邻对话"].replace("\n", " | ")[:400]
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    if s.values:
        amt = ", ".join(f"{k}={v[1]}元({v[0]})" for k, v in list(s.values.items())[:15] if v[0] in visible)
        if amt:
            lines.append("可核算金额: " + amt)
    return "\n".join(lines) if lines else "（没有查到匹配的记录）"


def calculate(s, action, visible):
    keys = action["items"]
    if any(k not in s.values or s.values[k][0] not in visible for k in keys):
        raise ValueError("未知金额编号")
    amounts = [s.values[k] for k in keys]
    if len(set(keys)) != len(keys):
        return {"缺口": "金额重复，须核实是否同一笔"}
    total = sum(Decimal(v) for _, v, _ in amounts)
    data = {"明细": keys, "合计元": str(total)}
    if "people" in action:
        source = action["people"]
        if source != "question" and source not in visible:
            raise ValueError("未知人数来源")
        text = s.turn.question if source == "question" else visible[source]["原文"]
        numbers = set(
            re.findall(
                r"(?<![\d.零一二两三四五六七八九十百千万])([1-9]\d{0,2}|[一二两三四五六七八九十])\s*个?人",
                text,
            )
        )
        if len(numbers) != 1:
            return {"缺口": "平摊人数不明确"}
        n = numbers.pop().replace("两", "二")
        n = int(n) if n.isdigit() else "〇一二三四五六七八九十".index(n)
        data.update(人数来源=source, 人数=n, 人均元=str((total / n).quantize(Decimal("0.01"))))
    return data


def date(s, a, visible):
    ref = a.get("ref", "question")
    if ref != "question" and ref not in visible:
        raise ValueError("未知日期来源")
    source = s.rows.get(ref)
    term = a.get("term", "")
    text = visible[ref]["原文"] if source else s.turn.question
    if not term or term not in text:
        raise ValueError("缺少有效的日期词")
    ts = source["timestamp"] if source else s.turn.now
    if source and (source.get("kind") == "profile" or ts is None):
        raise ValueError("该来源不支持日期推算")
    dt = datetime.fromtimestamp(ts, r._CST)
    term = re.sub(r"(?:早上|上午|下午|晚上|中午|清晨|凌晨)$", "", term)
    exact = re.fullmatch(r"(?:(\d{4})年|(今年|明年|去年|后年))?(\d{1,2})月(\d{1,2})[日号]?", term)
    next_wk = re.fullmatch(r"(下|本|这)(?:个)?(?:周|星期|礼拜)([一二三四五六日天])", term)
    if exact:
        year = (
            int(exact[1])
            if exact[1]
            else dt.year + {"今年": 0, "明年": 1, "去年": -1, "后年": 2, None: 0}[exact[2]]
        )
        day = dt.replace(year=year, month=int(exact[3]), day=int(exact[4]))
    elif term in _DAY_OFFSETS:
        day = dt + timedelta(days=_DAY_OFFSETS[term])
    elif next_wk:
        target_wd = "一二三四五六日".index("日" if next_wk[2] == "天" else next_wk[2])
        week_start = dt - timedelta(days=dt.weekday())
        offset_weeks = 1 if next_wk[1] == "下" else 0
        day = week_start + timedelta(days=offset_weeks * 7 + target_wd)
    else:
        window = r._date_range(term, ts)
        if not window:
            return {"缺口": "无法确定日期"}
        day = datetime.fromtimestamp(window[0], r._CST)
    return dict(原文=ref, 日期=day.date().isoformat(), 星期="星期" + "一二三四五六日"[day.weekday()])
