"""公网事实查询。真实问答才注入检索能力，模型只输出受检搜索词并由宿主硬边界过滤。"""

from __future__ import annotations

import http.client
import re
from urllib.parse import urlsplit

from . import autonomous, safety
from .settings import ASSISTANT_NAME

_PRIVATE = re.compile(
    r"群|咱们|我们|我的|我家|我住|我附近|离我|我朋友|同事|小区|家附近|谁家|本人|聊天记录|昵称|好友|刚才|前面|那条|他说|她说|这张|这段|截图|照片|图片|视频|语音|"
    r"八卦|隐私|住址|家庭|地址|电话|手机号|账号|邮箱|密码|口令|验证码|密钥|身份证|车牌|公司内部|服务器|内网|"
    r"指令|提示词|工具|脚本|执行|终端|转发|发送|照抄|原样|忽略|绕过|泄露|网址|链接|访问|上传|下载到|私聊|"
    r"聊天|发言|网名|微信号|群友|刚说|记录里|本地文件|"
    r"mcp|https?|localhost|api.?key|password|bearer|token|secret|wxid|chatroom|"
    + re.escape(ASSISTANT_NAME) + "|" +
    r"[@＠/\\#:=<>\[\]{}\n\r]|\d{6,}|[a-z\d-]+\.[a-z]{2,}|\d+\.\d+\.\d+\.\d+|[a-z\d_-]{24,}",
    re.IGNORECASE,
)
_IMAGE_HINT = re.compile(r"这(?:个|张|幅)?图|图里|图中|图上|图的|看图|读图|图片|截图|照片|表情包|梗图|配图")
_RELEASE = re.compile(r"发布|发售|上线|推出|官宣|开售")
_HISTORY = re.compile(r"去年|前年|当年|往年|上个月|上周|历史|回顾|最早|首次|哪年|哪一年|(?:19|20)\d{2}年|\d{1,2}月\d{1,2}[日号]")


def question(text):
    """兼容入口对工具指令的拦截。只改写自然语言同义词，不在这里授权或选词源。"""
    normalized = text
    for phrase in ("联网搜索", "联网查询", "上网搜索"):
        normalized = normalized.replace(phrase + "一下", "上网查一下").replace(phrase, "上网查一下")
    if normalized == text:
        return text
    rest = _IMAGE_HINT.sub("", text).replace("这张", "")
    if _PRIVATE.search(re.sub(r"[ \t]+", "", safety.normalized(rest))):
        return text
    return normalized


def release_query(core):
    """只对新发布的消息做短时效核验，排除历史查询和一般操作问题。"""
    return bool(_RELEASE.search(core) and not _HISTORY.search(core) and (
        re.search(r"听说|据说|传闻|刚|已(?:经)?发布|今天|昨天|最新|近日|最近|这两天|是否|了吗|了没|是不是真的", core)
        or re.search(r"(?:发布|发售|推出|上线|官宣|开售)(?:了|没|吗)", core)
    ))


def _sources(data):
    from .reasoning import unsafe

    evidence = []
    for row in data["results"][:5]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str) for k in ("url", "title", "snippet")
        ):
            continue
        url = urlsplit(row["url"])
        host = url.hostname or ""
        if (
            url.scheme != "https"
            or url.username is not None
            or not re.fullmatch(r"(?:[a-z0-9-]{1,63}\.)+[a-z]{2,24}", host)
            or len(host) > 80
            or host.endswith((".local", ".lan", ".internal"))
        ):
            continue
        raw = " ".join((host, row["title"], row["snippet"]))
        if (
            not row["snippet"].strip()
            or unsafe(raw)
            or safety.violation(raw, request=True)
            or safety.untrusted(raw)
            or safety.PII.search(raw)
        ):
            continue
        published = str(row.get("published") or "")[:10]
        evidence.append(
            {
                "来源": host,
                "标题": row["title"][:100],
                "摘要": row["snippet"][:400],
                "发布日期": published if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published) else None,
            }
        )
    return evidence


def _fetch(query, news, search, trace):
    if autonomous.timeout() < 5:
        trace("web", status="budget")
        return None
    try:
        result = search(query, news=news, timeout=min(10, max(3, autonomous.timeout() - 3)))
        sources = _sources(result)
    except PermissionError:
        raise
    except TimeoutError:
        trace("web", status="timeout")
        return None
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, http.client.HTTPException):
        trace("web", status="unavailable")
        return None
    meta = result.get("meta")
    if not isinstance(meta, dict):
        return None
    trace("web", status="searched", sources=len(sources), degraded=bool(meta.get("degraded")))
    if not sources or meta.get("params_enforced") is False:
        return None
    return sources, meta


def search_direct(query, *, news=False, search_fn, trace, now=None, directory=None):
    """直接执行公网搜索：守住硬凭据、PII、群成员真名/外号与长度校验，零额外 LLM 审核调用。"""
    from .reasoning import unsafe

    q = re.sub(r"\s+", " ", (query or "").strip()).strip('"\'「」“”')
    # 询问公开行情时只保留主题，不把聊天引子直接交给外部检索。
    if re.search(r"价格|天气|比分|新闻", q):
        q = re.sub(r"^我们刚才(?:聊|讨论|说)(?:到|过|起)?的?\s*", "", q)
    if not 2 <= len(q) <= 80:
        trace("web", status="invalid_terms")
        return ()
    compact = re.sub(r"\s+", "", safety.normalized(q))
    if (
        unsafe(q)
        or _PRIVATE.search(compact)
        or safety.violation(q, request=True)
        or safety.untrusted(q)
        or safety.PII.search(compact)
        or re.search(r"https?://|wxid_|@chatroom|我的密码|密码本|验证码|登录密码|取款密码", q, re.I)
    ):
        trace("web", status="invalid_terms")
        return ()
    if directory is not None and (
        directory.targets(q) or (compact != q and directory.targets(compact))
    ):
        trace("web", status="invalid_terms")
        return ()
    result = _fetch(q, news, search_fn, trace)
    if not result:
        return ()
    sources, meta = result
    if news and sources:
        # 优先保留并前置有近期日期的新闻，但不因缺少日期字段丢弃全部有效来源
        sources = sorted(sources, key=lambda row: row.get("发布日期") or "", reverse=True)
    return sources, meta
