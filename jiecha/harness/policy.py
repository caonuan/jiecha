"""精简工具授权：保留群物理范围、硬凭据检查与预算限制，取消多余的语义隐私拦截与本地/联网互斥。"""

import re
import time

from .. import autonomous
from .. import reasoning as r
from ..research import _day
from .protocol import ARCHIVE, TERMINAL, PERSON_ACTIONS


class ToolDenied(r.Blocked):
    """工具未获授权。"""


class MentionRequired(ValueError):
    """兼容保留类型。"""


_CREDENTIAL_QUERY = re.compile(r"密码本|验证码|凭证存放|登录密码|取款密码")


def resolve_member(s, key):
    """同时支持 p1 编号和直接填群成员昵称，避免模型写名字时白白报错。"""
    if key is None:
        return None
    if key in s.scope.members:
        return s.scope.members[key]
    d = s.scope.directory
    if d and isinstance(key, str):
        p = d.lookup(key.strip())
        if p.person and not p.ambiguous and p.group == s.scope.group:
            return p
    return None


def authorize(s, decision, visible):
    s.check()
    act = decision["action"]
    if act not in menu(s):
        s.trace("denial", stage="execute", reason="menu_changed", action=act)
        raise ValueError("当前不可用该工具")

    if act in ARCHIVE or act in {"media", "web_search", "public_lookup"}:
        if _CREDENTIAL_QUERY.search(s.turn.question):
            s.trace("denial", stage="privacy", reason="credential", action=act)
            raise r.Blocked("privacy")

    cmd = decision
    if "cursor" in decision:
        cmd = s.cursors.get(decision["cursor"])
        if not cmd:
            raise ValueError("无效分页游标")

    if "person" in decision:
        member = resolve_member(s, decision["person"])
        if member is None:
            raise ValueError("未找到对应的本群成员")
    elif act in PERSON_ACTIONS and len(s.scope.members) != 1:
        raise ValueError("需要指定具体成员")

    if act == "context":
        ref = decision["ref"]
        if ref not in visible or not s.rows[ref].get("id"):
            raise ValueError("未找到要展开的消息编号")

    if "start" in cmd or "end" in cmd:
        try:
            start, end = _day(cmd.get("start")), _day(cmd.get("end"), end=True)
        except (ValueError, OverflowError):
            raise ValueError("日期格式无效") from None
        if start is not None and end is not None and start >= end:
            raise ValueError("起始日期晚于结束日期")

    if act in ARCHIVE or act in {"media", "web_search", "public_lookup"}:
        if autonomous.timeout() <= 4 or not s.budget.available():
            raise TimeoutError("剩余时间不足")

    if act in ARCHIVE:
        s.budget.local = True
        if not s.budget.archive_end:
            s.budget.archive_end = time.monotonic() + 25
        s.trace("permission", action=act, result="group_scope")
    elif act in {"web_search", "public_lookup"}:
        s.budget.public = True
        s.trace("permission", action=act, result="web")
    elif act == "media":
        s.trace("permission", action=act, result="media")

    s.budget.tools += 1


def menu(s):
    b, c = s.budget, s.scope
    opts = set(TERMINAL)
    if s.stop_tools or not b.available() or autonomous.timeout() <= 4:
        return opts
    if not s.services.consult:
        return opts
    # 联网搜索不再与群内近聊、成员或引用互斥
    if s.services.web_search and not b.public:
        opts.add("web_search")
    if not c.directory:
        return opts
    opts.add("date")
    if s.values:
        opts.add("calculate")
    if s.services.media_source:
        opts.add("media")
    if not (b.archive_end and time.monotonic() >= b.archive_end):
        opts.add("recent")
        if s.services.stats:
            opts.add("stats")
        if s.services.step:
            opts.update(("search", "read"))
            if not c.window:
                opts.add("profile")
            if s.services.search_events:
                opts.add("search_events")
            if any(x.get("id") and not x.get("pending") for x in s.rows.values()):
                opts.add("context")
            if c.window and 86400 < c.window[1] - c.window[0] <= 31 * 86400:
                opts.add("period")
            if len(s.focus) == 2:
                opts.add("interaction")
    return opts
