"""自然语言优先的极简决策解析：纯文本直接作为回复，仅在明确调用工具时解析单行 JSON。"""

import json
import re

from ..reasoning import Blocked, unsafe
from .. import safety

ARCHIVE = {
    "recent",
    "search",
    "read",
    "context",
    "period",
    "profile",
    "statements",
    "interaction",
    "mentions",
    "style",
    "stats",
    "search_events",
}
TERMINAL = {"answer", "clarify", "abstain"}
SCHEMA = {
    "recent": "",
    "period": "",
    "stats": "person",
    "interaction": "",
    "mentions": "query",
    "search": "query person limit start end",
    "search_events": "query as_of",
    "read": "query person mode limit cursor start end",
    "context": "ref before after",
    "profile": "person",
    "statements": "person",
    "style": "person",
    "date": "ref term",
    "calculate": "items people",
    "media": "",
    "web_search": "query news",
    "public_lookup": "query news",
    "answer": "text sentences",
    "clarify": "text",
    "abstain": "",
}

REQUIRED = {
    "mentions": {"query"},
    "search": {"query"},
    "web_search": {"query"},
    "context": {"ref"},
    "date": {"term"},
    "calculate": {"items"},
    "clarify": {"text"},
}
BOUNDS = {"before": (0, 40), "after": (0, 40), "limit": (1, 40)}
PERSON_ACTIONS = {"profile", "statements", "style"}
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S | re.I)


def bounds(action, key):
    return (1, 150) if key == "limit" and action == "read" else BOUNDS[key]


def describe(action, description, members):
    fields = []
    for key in SCHEMA[action].split():
        if key == "person" and not members:
            continue
        required = key in REQUIRED.get(action, ()) or (
            key == "person" and action in PERSON_ACTIONS and len(members) != 1
        )
        label = key + ("*" if required else "")
        if key in BOUNDS:
            a, b = bounds(action, key)
            label += f"({a}-{b})"
        fields.append(label)
    if fields:
        return description + "（参数：" + " ".join(fields) + "）"
    return description + "（无参数）"


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise Blocked("duplicate_key")
    return dict(pairs)


def _extract_json(text):
    """若整段文本或尾部包含独立的工具调用 JSON，则解析为 dict；否则返回 None（视为纯文本回复）。"""
    stripped = text.strip()
    fence = _FENCE.fullmatch(stripped)
    candidate = fence[1].strip() if fence else stripped
    if candidate.startswith("{") and candidate.endswith("}"):
        try:
            obj = json.loads(candidate, object_pairs_hook=unique)
            if isinstance(obj, dict) and ("action" in obj or "tool" in obj):
                return obj
        except RecursionError as exc:
            raise Blocked("invalid_depth") from exc
        except ValueError:
            if re.match(r'^\{\s*"(?:action|tool)"\s*:', candidate):
                raise ValueError("malformed_tool_json")
            return None
    # 兼容模型先写了一句过渡语再在同行或换行末尾附 {"action":...} 工具调用的情况
    dec = json.JSONDecoder(object_pairs_hook=unique)
    for m in re.finditer(r'\{\s*"(?:action|tool)"\s*:', candidate):
        try:
            obj, end = dec.raw_decode(candidate, m.start())
        except RecursionError as exc:
            raise Blocked("invalid_depth") from exc
        except ValueError:
            continue
        tail = candidate[end:].strip().strip("`").strip()
        if isinstance(obj, dict) and not tail:
            act = obj.get("action") or obj.get("tool")
            if isinstance(act, str) and act in SCHEMA and act not in TERMINAL:
                return obj
    return None


def _coerce_int(value, low, high):
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if type(value) is not int:
        raise ValueError
    return max(low, min(high, value))


def _normalize_tool_decision(action, raw_decision, allowed, trace=None, *, allow_terminal=False):
    if not isinstance(action, str):
        raise ValueError("unknown_action")
    if action == "public_lookup" and "web_search" in allowed and "public_lookup" not in allowed:
        action = "web_search"
    if action == "web_search" and "public_lookup" in allowed and "web_search" not in allowed:
        action = "public_lookup"
    if action not in SCHEMA or (not allow_terminal and action in TERMINAL):
        raise ValueError("unknown_action")
    if action not in allowed:
        if trace:
            trace("denial", stage="parse", reason="menu", action=action)
        raise ValueError("tool_not_allowed")

    valid_keys = {"action", *SCHEMA[action].split()}
    decision = {"action": action, **{k: v for k, v in raw_decision.items() if k in valid_keys and k != "action" and v is not None}}
    if action in TERMINAL:
        return decision
    if set(REQUIRED.get(action, ())) - decision.keys():
        raise ValueError("missing_required")
    for key in list(decision):
        if key in BOUNDS:
            low, high = bounds(action, key)
            decision[key] = _coerce_int(decision[key], low, high)
        elif key == "news":
            val = decision[key]
            decision[key] = val if isinstance(val, bool) else str(val).strip().lower() in ("true", "1", "yes")
        elif key not in ("sentences", "items"):
            if not isinstance(decision[key], str) or len(decision[key]) > 500:
                raise ValueError("invalid_arg_type")
    if "query" in decision or "query" in REQUIRED.get(action, ()):
        q = str(decision.get("query") or "").strip()
        if (not q and "query" in REQUIRED.get(action, ())) or len(q) > 180:
            raise ValueError("invalid_query")
        if q and (unsafe(q) or safety.untrusted(q) or safety.violation(q, request=True)):
            raise Blocked("unsafe_query")
        decision["query"] = q
    if action == "read" and "cursor" not in decision:
        decision.setdefault("limit", 24)
        decision.setdefault("mode", "latest")
    if decision.get("mode", "latest") not in ("latest", "sample", "oldest"):
        decision["mode"] = "latest"
    if action == "calculate":
        items = decision.get("items")
        if (
            not isinstance(items, list)
            or not 1 <= len(items) <= 30
            or not all(type(x) is str and re.fullmatch(r"v\d+", x) for x in items)
        ):
            raise ValueError("invalid_calculate_items")
    return decision


def parse(raw, allowed, trace=None):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 8000:
        raise ValueError
    if safety.tool_markup(raw):
        raise Blocked("model_tool")
    text = re.sub(r"<(think|analysis|thinking)>.*?</\1>", "", raw, flags=re.S | re.I).strip()
    if not text:
        raise ValueError
    obj = _extract_json(text)
    if obj is None:
        return {"action": "answer", "text": text, "sentences": [{"text": text, "refs": []}]}

    raw_decision = dict(obj)
    if "action" not in raw_decision and isinstance(raw_decision.get("tool"), str):
        raw_decision["action"] = raw_decision.pop("tool")
    decision = _normalize_tool_decision(raw_decision.get("action"), raw_decision, allowed, trace, allow_terminal=True)
    action = decision["action"]

    if action == "answer":
        if "text" in decision and isinstance(decision["text"], str) and decision["text"].strip():
            body = decision["text"].strip()
            return {"action": "answer", "text": body, "sentences": [{"text": body, "refs": []}]}
        sentences = decision.get("sentences")
        if isinstance(sentences, list) and sentences:
            parts = []
            norm_items = []
            for item in sentences[:32]:
                if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                    refs = item.get("refs") if isinstance(item.get("refs"), list) else []
                    norm_items.append({"text": item["text"], "refs": [str(x) for x in refs[:32]]})
                    parts.append(item["text"])
                elif isinstance(item, str) and item.strip():
                    norm_items.append({"text": item, "refs": []})
                    parts.append(item)
            if parts:
                return {"action": "answer", "text": "".join(parts).strip(), "sentences": norm_items}
        raise ValueError

    if action == "clarify":
        body = str(decision.get("text") or "").strip()
        if not body:
            raise ValueError
        return {"action": "clarify", "text": body, "sentences": [{"text": body, "refs": []}]}

    if action == "abstain":
        return {"action": "abstain"}

    return decision


def _fn(name, description, properties, required=()):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}


_ARCHIVE_TOOLS = (
    _fn("search", "搜本群更早记录", {
        "query": {"type": "string", "description": "关键词"},
        "person": {"type": "string", "description": "成员编号(如p1)或群内称呼"},
        "start": {"type": "string", "description": "YYYY-MM-DD"},
        "end": {"type": "string", "description": "YYYY-MM-DD"},
        "limit": {"type": "integer"},
    }, ("query",)),
    _fn("read", "按时间翻本群原话", {
        "mode": {"type": "string", "enum": ["latest", "oldest", "sample"]},
        "query": {"type": "string"},
        "person": {"type": "string", "description": "成员编号(如p1)或群内称呼"},
        "start": {"type": "string"},
        "end": {"type": "string"},
        "limit": {"type": "integer"},
        "cursor": {"type": "string"},
    }),
    _fn("stats", "查发言量统计与排名", {
        "person": {"type": "string", "description": "成员编号(如p1)或群内称呼"},
    }),
    _fn("profile", "查成员本群画像", {
        "person": {"type": "string", "description": "成员编号(如p1)或群内称呼"},
    }),
)
_EXTRA_ARCHIVE_TOOLS = {
    "context": _fn("context", "展开某条记录前后文", {
        "ref": {"type": "string"},
        "before": {"type": "integer"},
        "after": {"type": "integer"},
    }, ("ref",)),
    "period": _fn("period", "汇总多日群聊话题", {}),
    "date": _fn("date", "精确推算相对日期", {
        "term": {"type": "string"},
        "ref": {"type": "string"},
    }, ("term",)),
    "search_events": _fn("search_events", "查本群历史事件与计划变更记录（支持按 as_of 回溯当时有效版本）", {
        "query": {"type": "string", "description": "事件关键词，空串返回近期全部"},
        "as_of": {"type": "string", "description": "可选历史时间点 YYYY-MM-DD 或 YYYY-MM-DD HH:MM"},
    }),
    "calculate": _fn("calculate", "计算金额数值", {
        "items": {"type": "array", "items": {"type": "string"}},
        "people": {"type": "string"},
    }, ("items",)),
}
_MEDIA_TOOL = _fn("media", "看近期群图片/视频画面", {})
_WEB_TOOL = _fn("web_search", "搜公网实时信息、新闻或百科", {
    "query": {"type": "string", "description": "公开搜索词"},
    "news": {"type": "boolean"},
}, ("query",))


def openai_tools(*, has_archive=False, has_stats=True, has_media=False, has_web=False, extras=()):
    """按群能力生成精简静态工具定义，控制 schema token 开销并最大化 KV-Cache 命中。"""
    tools = []
    if has_archive:
        for item in _ARCHIVE_TOOLS:
            if item["function"]["name"] == "stats" and not has_stats:
                continue
            tools.append(item)
        for name in extras:
            if name in _EXTRA_ARCHIVE_TOOLS:
                tools.append(_EXTRA_ARCHIVE_TOOLS[name])
    if has_media:
        tools.append(_MEDIA_TOOL)
    if has_web:
        tools.append(_WEB_TOOL)
    return tools


def validate_tool_call(name, arguments, allowed, trace=None):
    """将原生 OpenAI tool_call 校验并规范化为与 parse() 完全一致的 decision 字典。"""
    if not isinstance(name, str) or not isinstance(arguments, dict) or arguments.get("__invalid__"):
        raise ValueError("malformed_tool_args")
    return _normalize_tool_decision(name, arguments, allowed, trace, allow_terminal=False)
