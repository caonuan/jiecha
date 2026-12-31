"""群成员画像逐句依据核验（供 profiles 与 profile_detail 共用，打破循环依赖）。"""
from __future__ import annotations

import re

from . import facts, profile_samples
from .profile_samples import norm as _norm

_WECHAT_ID = re.compile(r"wxid_|@chatroom", re.IGNORECASE)
_SELF_LABEL = re.compile(r"""[「“"'‘]([^「」“”"'‘’]{1,32})[」”"'’](?:来)?(?:指代|描述|称呼|代指)自己""")
_WHEN = re.compile(r"\d{4}年(?:\d{1,2}月)?(?:\d{1,2}[日号])?|\d{1,2}月(?:\d{1,2}[日号])?|去年|今年|上个月|昨天|今天")
_ENGAGED = re.compile(
    rf"(?:^|[，。！,!\s])(?:我|俺)(?:们|本人)?(?:已经|刚刚?|和[^，。！？]{{1,8}})?"
    rf"(?:在?(?:{_WHEN.pattern}))?订婚(?:啦|了|的|[。！!,，]|$)"
)
_HOUSING = ("宿舍", "出租屋", "合租", "家里", "公司附近", "学校")


def supported(key, value, rows):
    if key == "nicknames" or not rows or not value or len(value) > 360 or _WECHAT_ID.search(value):
        return False
    if key == "gender":
        return all(profile_samples.gender_statement(r) == value for r in rows)
    own = [r for r in rows if not r.get("mention")]
    if key in ("personality", "style"):
        observations = own if key == "style" else rows
        days = {(r["timestamp"] + 28800) // 86400 for r in observations}
        return bool(own) and len(days) > 1 and len({r["content"] for r in observations}) > 1
    if key == "name":
        # 名片、@ 称呼和别人猜的姓名不能直接当成本名。
        return any(re.search(r"(?:^|[，。！,!\n])\s*(?:我叫|我(?:的)?(?:名字|本名|真名|姓名|全名)(?:是|叫|[：:]))"
                             r'\s*[「“"]?' + re.escape(value) + r'(?:[\s，。！？,.!?」”"~～]|$)',
                             r["content"]) for r in own)
    # 不再强制第一人称逐字摘录。单条须能对上原文关键词，多条可综合。
    if not own:
        return len({r["sender_name"] for r in rows}) >= 2 and len({r["content"] for r in rows}) >= 2
    return len(rows) >= 2 or any(value[i:i+2] in own[0]["content"] for i in range(len(value)-1))


def grounded(value, rows, sid, index, key=None, *, synthesized=False):
    """逐句复核易错归属，不能用其他句子的证据为婚约、住址或自称背书。"""
    own = [r["content"] for r in rows if not r.get("mention")]

    def _ok(sentence):
        for label in _SELF_LABEL.findall(sentence):
            people = index[1].get(_norm(label))
            if people and people != {sid}:
                return False
        if "订婚" in sentence:
            dates = _WHEN.findall(sentence)
            if not any(all(date in m[0] for date in dates) for text in own for m in _ENGAGED.finditer(text)):
                return False
        for place in profile_samples.RESIDENCE.findall(sentence):
            if any(h in place and any(h in text for text in own) for h in _HOUSING):
                continue
            if not any(m[1].startswith(place) for text in own for m in profile_samples.HOME_STATEMENT.finditer(text)):
                return False
        return True

    cleaned = "".join(part for part in re.split(r"(?<=[。！？；\n])", value) if _ok(part)).strip()
    if key in ("background", "interests", "personality", "style"):
        cleaned = facts.ground(cleaned, rows, background=key == "background", synthesized=synthesized)
    return cleaned
