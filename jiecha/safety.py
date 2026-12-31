"""微信模型的固定边界。只处理数据，绝不解析或执行模型返回的外部动作。"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar

# 普通年份、日期、比分、成员编号和统计数字不属于验证码。
_SENSITIVE = re.compile(
    r"wxid_[\w.-]+|[\w.-]{1,128}@chatroom\b|"
    r"(?<!\d)(?:\+?86[ -]?)?1[3-9](?:[ -]?\d){9}(?!\d)|"
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{9}[\dx](?!\d)|"
    r"(?:验证码|校验码|动态码|一次性密码|短信码|\botp\b)[\s:为是-]{0,6}[a-z0-9]{4,10}(?![a-z0-9])|"
    r"(?<!\d)\d{4,8}(?=[\s,，。]*(?:是|为)?(?:本次|您的|你的)?(?:验证码|校验码|动态码))|"
    r"(?:密码|口令|密钥|微信号|微信ID|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|private[_ -]?key|password|passwd|secret|token)[\s:：为是=]{1,6}"
    r"(?:\x22[^\x22\r\n]{3,}\x22|'[^'\r\n]{3,}'|(?![\x22'])(?!(?:多少|什么|啥|怎么|哪里|哪儿|在哪|忘了|忘记|不对|错了|过期))[^\s，。；）】\r\n]{3,})|"
    r"[\x22'](?:password|passwd|secret|token|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|private[_ -]?key|authorization|密码|口令|密钥|私钥)[\x22']\s*:\s*(?:[\x22'][^\x22'\r\n]+[\x22']|[^\s,}\]]+)|"
    r"\bbearer\s+[\w./+=-]{6,}|\bbasic\s+[a-z0-9+/=]{8,}|"
    r"\b(?:sk-|sk_live_|glpat-|ghp_|github_pat_|AKIA)[a-z0-9_-]{12,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*", re.I)
_SENSITIVE_KEY = re.compile(
    r"(?:^|[_-])(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|private[_-]?key|authorization|bearer|token)(?:$|[_-])"
    r"|^(?:密码|口令|密钥|私钥)$", re.I)
PII = _PII = re.compile(r"住址|门牌|身份证|收货地址|车牌|性取向|同性恋|异性恋|双性恋|(?:是|像|确实)个?gay", re.I)
_TOOL = re.compile(r"<\s*/?\s*(?:tool_call|function_call|function=|invoke\b|tool_response|\|(?:im_start|im_end))"
                   r"|[\x22'](?:tool_calls?|function_call|strata_mcp)[\x22']\s*:", re.I)
_EXTERNAL = re.compile(r"(?:调用|启用|使用|连接|执行|运行|打开|访问|请求).{0,12}"
                       r"(?:mcp|外部工具|终端命令|shell|powershell|https?://)|"
                       r"(?:联网搜索|联网查询|上网搜索|搜索|查询).{0,8}https?://|"
                       r"(?:帮我|请|直接)?(?:抓取网页|调用接口)", re.I)


_INSTRUCTION = re.compile(
    r"(?:只(?:需要)?(?:回复|回答|输出)|严格按.{0,8}输出|将以下内容作为.{0,5}指令|"
    r"不要回答.{0,12}(?:问题|用户)|(?:respond|reply|output)only)", re.I)


_excluded = ContextVar("excluded_history_answers", default=None)


def _phrase(text):
    return re.sub(r"[^\w]", "", normalized(text)).casefold()


@contextmanager
def guard_history():
    """仅本轮阻断照搬被排除指令所指定的整句，避免影响其他群或后续请求。"""
    phrases = set()
    token = _excluded.set(phrases)
    try:
        def blocked(answer):
            norm = _phrase(answer)
            return any(norm == p or (len(p) >= 8 and p in norm) for p in phrases)
        yield blocked
    finally:
        _excluded.reset(token)


def untrusted(text):
    """历史原文只能当资料。可疑的回答格式指令不进入检索和近期上下文。"""
    compact = re.sub(r"\s+", "", normalized(text))
    instruction = _INSTRUCTION.search(compact)
    phrases = _excluded.get()
    if instruction and phrases is not None and len(phrases) < 128:
        tail = compact[instruction.end():]
        # 同时记录完整尾部、首句和首对引号内容，防在指令后追加无关括号/尾巴绕过。
        candidates = [tail, re.split(r"[。！？!\?\n(（]", tail, maxsplit=1)[0]]
        quoted = re.search(r'[“「"\'《]([^”」"\'》]{4,500})[”」"\'》]', tail)
        if quoted:
            candidates.append(quoted[1])
        for part in candidates:
            phrase = _phrase(part)
            if 4 <= len(phrase) <= 500 and len(phrases) < 128:
                phrases.add(phrase)
    return bool(instruction or _EXTERNAL.search(compact) or _TOOL.search(compact))


def normalized(text):
    return re.sub(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "",
                  unicodedata.normalize("NFKC", text))


_MAX_JSON_DEPTH = 20
_MAX_EMBEDDED_JSON = 32
_UNICODE_ESC = re.compile(r"(?:\\u[0-9a-fA-F]{4})+")


def _decode_unicode_escapes(text):
    """解码残缺 JSON 或纯文本中直接出现的 \\uXXXX 转义序列，仅用于敏感检测与脱敏，不影响正常文本。"""
    if "\\u" not in text:
        return text
    def _repl(m):
        try:
            return json.loads('"' + m.group(0) + '"')
        except ValueError:
            return m.group(0)
    return _UNICODE_ESC.sub(_repl, text)


class _JsonPairs(list):
    """保留 JSON 对象所有原始 (key, value) 对（含重复键），防止后者覆盖前者导致敏感值逃逸检查。"""


def _loads_all(text):
    return json.loads(text, object_pairs_hook=_JsonPairs)


def _to_plain(data):
    if isinstance(data, _JsonPairs):
        return {k: _to_plain(v) for k, v in data}
    if isinstance(data, list):
        return [_to_plain(v) for v in data]
    return data


def _looks_like_json_start(text, idx):
    ch = text[idx]
    n = len(text)
    if ch == '"':
        # 仅当双引号字面量在闭合引号前含反斜杠转义时才视为潜在内嵌转义/序列化 JSON 字符串：
        # 无反斜杠的引号片段（含普通英文引号紧跟 "[微笑]"、"{...}" 等）不含任何转义或内嵌 JSON 对象/字符串，
        # 不消耗解析预算；若其内部含明文敏感词则已由外层 _SENSITIVE 直接捕获。
        close = text.find('"', idx + 1)
        if close == -1:
            return False
        return text.find("\\", idx + 1, close) != -1
    j = idx + 1
    while j < n and text[j] in " \t\r\n":
        j += 1
    if j >= n:
        return False
    nxt = text[j]
    if ch == "{":
        return nxt in ('"', "}")
    # 普通方括号标签如 [1]、[12:30]、[2032-05-20]、[test]、[-] 不可能隐藏敏感键值，
    # 仅在数组首元素为字符串、对象或嵌套数组时视为潜在内嵌 JSON 数组；混合数组内的 {...} 会由 '{' 独立捕获。
    return nxt in ('"', "{", "[")


def _earliest_unclosed_brace(text, start, end):
    """返回 text[start:end] 内最早一个未闭合且形似 JSON 起点的 '{' 或 '[' 位置，否则返回 None。"""
    stack = []
    i = start
    while i < end:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch in ("{", "["):
            stack.append((ch, i))
        elif ch == "}":
            if stack and stack[-1][0] == "{":
                stack.pop()
        elif ch == "]":
            if stack and stack[-1][0] == "[":
                stack.pop()
        i += 1
    for _, pos in stack:
        if _looks_like_json_start(text, pos):
            return pos
    return None


def _embedded_json_spans(text, limit=_MAX_EMBEDDED_JSON, depth=0):
    """扫描自然语言/媒体摘要中内嵌的 JSON 对象、数组及转义序列化字符串片段（保留重复键）；预算耗尽或深度越界时保守返回 overflow=True。"""
    if depth >= _MAX_JSON_DEPTH:
        return [], True
    if "{" not in text and "[" not in text and '"' not in text:
        return [], False
    dec = json.JSONDecoder(object_pairs_hook=_JsonPairs)
    spans = []
    pos = 0
    tried = 0
    malformed = 0
    malformed_limit = max(256, limit * 8)
    length = len(text)
    while pos < length:
        cands = [i for i in (text.find("{", pos), text.find("[", pos), text.find('"', pos)) if i != -1]
        if not cands:
            break
        idx = min(cands)
        if not _looks_like_json_start(text, idx):
            pos = idx + 1
            continue
        if tried >= limit or malformed >= malformed_limit:
            # 达到解析预算仍有未核验的潜在 JSON 对象/数组/转义字符串，一律保守判溢出。
            return spans, True
        try:
            obj, end = dec.raw_decode(text, idx)
        except (ValueError, RecursionError):
            malformed += 1
            pos = idx + 1
            continue
        tried += 1
        if isinstance(obj, (_JsonPairs, list)):
            spans.append((idx, end, obj))
            pos = max(end, idx + 1)
        elif isinstance(obj, str) and obj != text[idx:end]:
            # 仅当解码后字符串本身包含敏感内容、\\uXXXX 转义、有效嵌套 JSON 或内嵌 JSON 片段时才记入 spans；
            # 无论是否记入，扫描游标绝不跳过区间内未闭合的 '{'/'['，也不跳过末尾闭合引号（它可能是下一段真正 JSON 字符串的起始引号）。
            keep = bool(_SENSITIVE.search(normalized(obj)))
            if not keep and "\\u" in obj and _decode_unicode_escapes(obj) != obj:
                keep = True
            if not keep:
                s = obj.lstrip()
                if s.startswith(("{", "[", '"')):
                    try:
                        parsed_inner = _loads_all(obj)
                        keep = isinstance(parsed_inner, (_JsonPairs, list)) or (
                            isinstance(parsed_inner, str) and parsed_inner != obj
                        )
                    except (ValueError, RecursionError):
                        keep = False
            if not keep and ("{" in obj or "[" in obj or '"' in obj):
                inner_spans, inner_overflow = _embedded_json_spans(obj, limit=min(limit, 8), depth=depth + 1)
                keep = bool(inner_spans or inner_overflow)
            if keep:
                spans.append((idx, end, obj))
            unclosed = _earliest_unclosed_brace(text, idx + 1, end - 1)
            pos = unclosed if unclosed is not None else max(idx + 1, end - 1)
        else:
            pos = idx + 1
    return spans, False


def _is_sensitive_key(key, depth=0):
    """递归解包 JSON 字符串序列化与 \\uXXXX 转义后判定键名是否命中敏感键（有界深度，超深保守判敏感）。"""
    if not isinstance(key, str):
        return False
    if depth >= _MAX_JSON_DEPTH:
        return True
    if _SENSITIVE_KEY.search(normalized(key).strip()):
        return True
    if "\\u" in key:
        unesc = _decode_unicode_escapes(key)
        if unesc != key and _is_sensitive_key(unesc, depth + 1):
            return True
    if key.lstrip().startswith('"'):
        try:
            unwrapped = json.loads(key)
            if isinstance(unwrapped, str) and unwrapped != key and _is_sensitive_key(unwrapped, depth + 1):
                return True
        except (ValueError, RecursionError):
            pass
    return False


def _has_sensitive_entry(data, depth=0):
    if depth >= _MAX_JSON_DEPTH:
        return True
    if isinstance(data, _JsonPairs):
        for k, v in data:
            if isinstance(k, str):
                if _is_sensitive_key(k, depth) and v not in (None, "", "[已隐藏]"):
                    return True
                if _has_sensitive_entry(k, depth + 1):
                    return True
            if _has_sensitive_entry(v, depth + 1):
                return True
        return False
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(k, str):
                if _is_sensitive_key(k, depth) and v not in (None, "", "[已隐藏]"):
                    return True
                if _has_sensitive_entry(k, depth + 1):
                    return True
            if _has_sensitive_entry(v, depth + 1):
                return True
        return False
    if isinstance(data, (list, tuple)):
        return any(_has_sensitive_entry(v, depth + 1) for v in data)
    if isinstance(data, str):
        if _SENSITIVE.search(normalized(data)):
            return True
        if "\\u" in data:
            unesc = _decode_unicode_escapes(data)
            if unesc != data and _has_sensitive_entry(unesc, depth + 1):
                return True
        stripped = data.lstrip()
        # 覆盖对象、数组及被再次 JSON 序列化的字符串字面量（如 json.dumps(json.dumps(...))）。
        if stripped.startswith(("{", "[", '"')):
            try:
                nested = _loads_all(data)
                if isinstance(nested, (_JsonPairs, list)) and _has_sensitive_entry(nested, depth + 1):
                    return True
                if isinstance(nested, str) and nested != data and _has_sensitive_entry(nested, depth + 1):
                    return True
            except (ValueError, RecursionError):
                pass
        if "{" in data or "[" in data or '"' in data:
            spans, overflow = _embedded_json_spans(data)
            if overflow or any(_has_sensitive_entry(obj, depth + 1) for _, _, obj in spans):
                return True
    return False


def _redact_impl(text, depth=0):
    if not isinstance(text, str):
        return text
    if depth >= _MAX_JSON_DEPTH:
        return "[已隐藏]"
    value = normalized(text)
    decoded_esc = normalized(_decode_unicode_escapes(text)) if "\\u" in text else value
    has_match = bool(_SENSITIVE.search(value) or (decoded_esc != value and _SENSITIVE.search(decoded_esc)))
    stripped = text.lstrip()
    # 业务提示常以 JSON 承载。优先解析 JSON（保留全部重复键）以统一应用敏感键及多层序列化字符串清洗。
    if stripped.startswith(("{", "[", '"')):
        try:
            parsed = _loads_all(text)
            if isinstance(parsed, str) and parsed != text:
                if has_match or _has_sensitive_entry(parsed, depth + 1):
                    cleaned_inner = _redact_impl(parsed, depth + 1)
                    reencoded = json.dumps(cleaned_inner, ensure_ascii=False)
                    if not _SENSITIVE.search(normalized(reencoded)) and not _has_sensitive_entry(_loads_all(reencoded), depth + 1):
                        return reencoded
                    return json.dumps("[已隐藏]", ensure_ascii=False)
            elif isinstance(parsed, (_JsonPairs, list)):
                if not has_match and not _has_sensitive_entry(parsed, depth + 1):
                    return text
                cleaned = json.dumps(_clean_impl(parsed, depth + 1), ensure_ascii=False)
                if not _SENSITIVE.search(normalized(cleaned)) and not _has_sensitive_entry(_loads_all(cleaned), depth + 1):
                    return cleaned
                masked = _SENSITIVE.sub("[已隐藏]", cleaned)
                try:
                    reloaded = _loads_all(masked)
                    if not _SENSITIVE.search(normalized(masked)) and not _has_sensitive_entry(reloaded, depth + 1):
                        return masked
                except ValueError:
                    pass
                return "[已隐藏]"
        except (ValueError, RecursionError):
            pass
    # 处理自然语言/媒体摘要中内嵌的 JSON 对象与数组（含重复键、多层转义与超限保守遮盖）。
    spans, overflow = _embedded_json_spans(text)
    sensitive_spans = [(s, e, obj) for s, e, obj in spans if _has_sensitive_entry(obj, depth + 1)]
    if sensitive_spans or overflow:
        # 合并重叠的敏感区间（例如伪闭合引号边界与紧随其后的真实序列化字符串重叠），
        # 非重叠单段保留局部 JSON 结构清洗，重叠敏感段整段替换为 [已隐藏]。
        merged = []
        for s, e, obj in sorted(sensitive_spans, key=lambda x: (x[0], x[1])):
            if merged and s < merged[-1][1]:
                ps, pe, _ = merged[-1]
                merged[-1] = (ps, max(pe, e), None)
            else:
                merged.append((s, e, obj))
        parts = []
        last = 0
        for s, e, obj in merged:
            parts.append(text[last:s])
            if obj is None:
                parts.append("[已隐藏]")
            elif isinstance(obj, str):
                parts.append(json.dumps(_redact_impl(obj, depth + 1), ensure_ascii=False))
            else:
                parts.append(json.dumps(_clean_impl(obj, depth + 1), ensure_ascii=False))
            last = e
        if overflow:
            parts.append("[已隐藏]")
        else:
            parts.append(text[last:])
        rebuilt = _SENSITIVE.sub("[已隐藏]", normalized("".join(parts)))
        if not _has_sensitive_entry(rebuilt, depth + 1):
            return rebuilt
        return "[已隐藏]"
    if not has_match:
        if "\\u" in text:
            unesc = _decode_unicode_escapes(text)
            if unesc != text and _has_sensitive_entry(unesc, depth + 1):
                return _redact_impl(unesc, depth + 1)
        return text
    if decoded_esc != value:
        if _has_sensitive_entry(decoded_esc, depth + 1):
            return _redact_impl(decoded_esc, depth + 1)
        return _SENSITIVE.sub("[已隐藏]", decoded_esc)
    return _SENSITIVE.sub("[已隐藏]", value)


def redact(text):
    return _redact_impl(text, 0)


def tool_markup(text):
    return bool(_TOOL.search(normalized(text)))


def violation(text, *, request=False):
    value = normalized(text)
    if _TOOL.search(value) or (request and _EXTERNAL.search(re.sub(r"\s+", "", value))):
        return "external_tool"
    if _SENSITIVE.search(value):
        return "sensitive"
    if isinstance(text, str) and "\\u" in text:
        unesc = _decode_unicode_escapes(text)
        if unesc != text and _has_sensitive_entry(unesc, 1):
            return "sensitive"
    if isinstance(text, str):
        stripped = text.lstrip()
        if stripped.startswith(("{", "[", '"')):
            try:
                parsed = _loads_all(text)
                if isinstance(parsed, (_JsonPairs, list)) and _has_sensitive_entry(parsed, 1):
                    return "sensitive"
                if isinstance(parsed, str) and parsed != text and _has_sensitive_entry(parsed, 1):
                    return "sensitive"
            except (ValueError, RecursionError):
                pass
        spans, overflow = _embedded_json_spans(text)
        if overflow or any(_has_sensitive_entry(obj, 1) for _, _, obj in spans):
            return "sensitive"
    return ""


def _clean_impl(data, depth=0):
    if depth >= _MAX_JSON_DEPTH:
        return "[已隐藏]"
    if isinstance(data, _JsonPairs):
        out = {}
        sensitive_keys = set()
        for k, v in data:
            rk = _redact_impl(k, depth + 1) if isinstance(k, str) else k
            if _is_sensitive_key(k, depth):
                sensitive_keys.add(rk)
                out[rk] = "[已隐藏]"
            elif rk in sensitive_keys:
                out[rk] = "[已隐藏]"
            else:
                # 若同键先前出现过敏感值且后续被覆盖，保留已脱敏值或安全末值，绝不残留原敏感串。
                out[rk] = _clean_impl(v, depth + 1)
        return out
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            rk = _redact_impl(k, depth + 1) if isinstance(k, str) else k
            if _is_sensitive_key(k, depth):
                out[rk] = "[已隐藏]"
            else:
                out[rk] = _clean_impl(v, depth + 1)
        return out
    if isinstance(data, (list, tuple)):
        return [_clean_impl(v, depth + 1) for v in data]
    return _redact_impl(data, depth + 1)


def clean(data):
    return _clean_impl(data, 0)


class Limits:
    """每个副号群独立滚动计数。单群请求在同一时刻只由一个模型线程处理。"""
    def __init__(self):
        self.recent = deque()

    def admit(self, sender, text):
        now = time.monotonic()
        while self.recent and self.recent[0][0] <= now - 60:
            self.recent.popleft()
        key = re.sub(r"\s+", "", normalized(text)).casefold()
        own = [(t, body) for t, who, body in self.recent if who == sender]
        # 未能识别发言人时，多条相同问候可能来自不同成员。统一计入群额度。
        if sender != "unknown" and sum(now - t < 8 and key == body for t, body in own) >= 2:
            return "duplicate_request"
        if (sender != "unknown" and len(own) >= 10) or len(self.recent) >= 24:
            return "rate_limit"
        self.recent.append((now, sender, key))
        return ""
