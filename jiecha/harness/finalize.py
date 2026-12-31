"""轻量级出口处理：只守硬格式、硬凭据与微信政策底线，取消多轮自审与逐句删稿。"""

import re

from .. import activity, reasoning as r, safety

_FENCE = re.compile(r"^\s*```(?:\w+)?\s*(.*?)\s*```\s*$", re.S)
_INTERNAL_REF = re.compile(r"\s*[\[【(（]\s*(?:e\d+|w\d+|c\d+|p\d+|v\d+)(?:\s*[,，、]\s*(?:e\d+|w\d+|c\d+|p\d+|v\d+))*\s*[\]】)）]")
_MD_BOLD = re.compile(r"\*\*([^*\n]{1,60})\*\*")
_MD_HEADING = re.compile(r"(?m)^\s*#{1,4}\s+")
_LIST_ITEM = re.compile(r"^(?:[-•·*]|\d+[.、)）]|来源\b)")
_END_PUNCT = tuple("。！？!?，,；;：:…~～")


def _normalize_breaks(value):
    """消除微信气泡里突兀的空行（\\n\\n），并将短的两行 AI 模板合为自然单段。"""
    if "\n" not in value:
        return value
    lines = [ln.strip() for ln in value.replace("\r\n", "\n").splitlines() if ln.strip()]
    if len(lines) <= 1:
        return lines[0] if lines else ""
    if (len(lines) == 2 and len(value) <= 140
            and not _LIST_ITEM.match(lines[0]) and not _LIST_ITEM.match(lines[1])):
        sep = "" if lines[0].endswith(_END_PUNCT) else "，"
        return lines[0] + sep + lines[1]
    return "\n".join(lines)


def clean_text(text):
    if not isinstance(text, str):
        return ""
    value = re.sub(r"<(think|analysis|thinking)>.*?</\1>", "", text, flags=re.S | re.I).strip()
    fence = _FENCE.fullmatch(value)
    if fence:
        value = fence[1].strip()
    value = _INTERNAL_REF.sub("", value)
    value = _MD_BOLD.sub(r"\1", value)
    value = _MD_HEADING.sub("", value)
    value = _normalize_breaks(value.strip())
    return value.strip()


def trim_to_limit(text, limit):
    """极端超长兜底：按句末边界自然收口，避免截断成半句。"""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in ("。", "！", "!", "？", "?", "\n"):
        pos = cut.rfind(sep)
        if pos >= limit // 2:
            return cut[: pos + 1].strip()
    return cut.rstrip("，,、：: ") + "…" if limit > 2 else cut


def safe(text, limit, emoji, visual=False, trace=None):
    if not isinstance(text, str):
        raise r.Blocked("markup")
    text = clean_text(text)
    if text and re.search(
        r'```|</?(?:tool_call|analysis|think|system|assistant|function)\b|\{\s*"(?:action|tool)"\s*:',
        text,
        re.I,
    ):
        raise r.Blocked("markup")
    if safety.tool_markup(text):
        if trace:
            trace("denial", stage="output", reason="tool_markup")
        raise r.Blocked("unsafe_reply")
    issue = safety.violation(text)
    if issue == "sensitive":
        text = safety.redact(text)
        issue = safety.violation(text)
    if issue:
        if trace:
            trace("denial", stage="output", reason=issue)
        raise r.Blocked("unsafe_reply")
    return r._answer(text, limit, emoji)


def prepare_reply(s, raw_text, visible):
    """格式化称呼与日期，执行轻量化出口检查。"""
    t, c = s.turn, s.scope
    body = clean_text(raw_text)
    if re.search(
        r"(?:^|[，。！!\s])(?:今晚|今天|明天)?(?:我|哥们)(?:来|今晚|今天|明天|肯定|一定)?(?:请客|买单|付钱|给你转账|保证到场)",
        body,
    ):
        raise r.Blocked("personal_commitment")
    if "覆盖范围" in s.data:
        _, notice = r._coverage(c.window, t.now, [s.rows[k] for k in visible])
        if notice and not body.startswith(notice):
            body = notice + re.sub(
                r"^(?:这|本|上|整)(?:个)?(?:周|星期|礼拜|月)(?:群里|群内|群聊|群)?(?=主要|基本|就|都是|的?(?:主题|核心|话题))",
                "这里",
                body,
            )
    if c.directory and not s.media and not s.preserve_names and body:
        parts = re.split(r'(“[^”]+”|「[^」]+」|"[^"]+")', body)
        body = "".join(
            v if i % 2 and any(v[1:-1] in row.get("原文", "") for row in visible.values()) else c.directory.render(v)
            for i, v in enumerate(parts)
        )
    body = activity.calendar(body, t.now)
    return safe(body, t.limit, t.persona.get("emoji", False), bool(s.media), s.trace)
