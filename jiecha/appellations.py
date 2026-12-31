"""一轮一个群的称呼索引。一次扫描保留原文位置，替换结果永不重新匹配。"""
from __future__ import annotations

import re
from collections import defaultdict

from .profile_samples import kinship_reference, norm

_SKIP = frozenset("我 你 您 他 她 它 的 了 是 在 和 与 也 有 说 自己 本人 群成员 发送人未知 群主 所有人 全体成员 everyone all".split())
_PROTECT = re.compile(r"https?://[^\s，。！？、]+|[\w.+-]+@[\w.-]+\.[a-z]+|wxid_[a-z0-9_-]+|`[^`\n]+`", re.I)
# 单字只在明确的人名位置认领，避免误替换普通词中的一个字。
_LEFT = re.compile(r"(?:^|[^\w]|介绍|分析|剖析|评价|看看|问问|聊聊|说说|提到|说|叫|找|问|给|和|跟|与|或|是|让|比|还有|一下|谢谢|请问)$")
_RIGHT = re.compile(r"(?:$|[^\w]|的|说|是|和|与|跟|呢|也|又|在|去|有|会|来|想|要|就|还|都|挺|不|比|今天|最近|昨天|平时|分别|倾向|选择|支持|表态|怎么|咋|喜欢|觉得|到底|发|提|叫|最|很|更|真|看|回|能|打|做|这|刚|好像|经常)")


# 数字昵称跟在判断动词后时，还要有表态、行动等线索，避免把数学问题误判成人物问题。
_OPINION = re.compile(r"(?:觉得|认为|猜|估计|看好)$")
_PERSON_VERB = re.compile(r"(?:会|想|怎么|咋|支持|表态|倾向|选择|喜欢|觉得|说|来|去|能|要|打算|的态度|的想法)")


def key(text):
    return re.sub(r"[\s\u200b\ufeff]", "", norm(text))


def _word(text):
    return bool(text) and text.isascii() and (text.isalnum() or text == "_")


def contains_label(text, label):
    """只认原文中的完整称呼。字母允许大小写变化，不能从账号、链接或长单词中截取。"""
    index = Index({"": [label]})
    return any(text[i:j].lower() == label.lower() for i, j, *_ in index.spans(text))


class Index:
    def __init__(self, labels, *, prefixes=None):
        self.owners = defaultdict(set)
        for sid, names in labels.items():
            for name in names:
                token = key(name)
                if (token and token not in _SKIP and len(token) <= 128 and token != key(sid)
                        and not re.search(r"wxid_|@chatroom|[\r\n]", name, re.I)
                        and any(c.isalnum() for c in token)):
                    self.owners[token].add(sid)
        # 只展开已有完整群名片里可唯一确定的前缀。派生写法不能用来识别发言账号。
        self.derived = set()
        self.derived_sources = defaultdict(set)
        if prefixes:
            variants = defaultdict(set)
            for label, owners in self.owners.items():
                head, sep, tail = label.partition("的")
                source = self.unique(head)
                if sep and len(tail) >= 2 and source is not None and source not in owners:
                    for alias in prefixes.get(source, ()):
                        token = key(alias)
                        variant = token + sep + tail
                        if self.unique(token) == source and variant not in self.owners:
                            variants[variant].update(owners)
                            self.derived_sources[variant].add(source)
            self.owners.update(variants)
            self.derived.update(variants)
        by_first = defaultdict(list)
        for token in self.owners:
            by_first[token[0]].append(token)
        self.starts = {c: sorted(tokens, key=len, reverse=True) for c, tokens in by_first.items()}

    def unique(self, token):
        people = self.owners.get(token)
        return next(iter(people)) if people and len(people) == 1 else None

    def spans(self, text, *, potential=False):
        chars, offsets = [], []
        for pos, char in enumerate(text):
            # 不允许跨行或跨微信 @ 结束符拼出另一个人。
            folded = "\n" if char in "\r\n\u2005" else key(char)
            chars.append(folded)
            offsets.extend([pos] * len(folded))
        flat = "".join(chars)
        protected = set()
        for m in _PROTECT.finditer(text):
            protected.update(range(*m.span()))
        i = 0
        while i < len(flat):
            if i > 0 and offsets[i] == offsets[i - 1]:
                i += 1
                continue
            start = offsets[i]
            for token in self.starts.get(flat[i], ()):
                if not flat.startswith(token, i):
                    continue
                j = i + len(token)
                # 防止 NFKC 合字展开字符（如 ﬁ/№）中间被截断导致错位。
                if j < len(flat) and offsets[j] == offsets[j - 1]:
                    continue
                end = offsets[j-1] + 1
                left, right = text[:start], text[end:]
                if (_word(token[0]) and _word(norm(left[-1:]))
                        or _word(token[-1]) and _word(norm(right[:1]))):
                    continue
                if ((len(token) == 1 and not potential) or token.isdecimal()) and not (_LEFT.search(left) and _RIGHT.match(right)):
                    if not (token.isdecimal() and _OPINION.search(left) and _PERSON_VERB.match(right)):
                        continue
                if token.isdecimal() and re.match(r"\s*(?:[号年月日点分秒元块万千百人次个条岁折%％]|[.:：/-]\d)", right):
                    continue
                # 歧义和亲属用语也要占住整个区间，不能降级到内部短称呼。
                if token in self.derived and re.search(r"[客餐大展饭会礼歌舞影门前]$", left):
                    i = j
                    break
                if (not protected.intersection(range(start, end))
                        and not kinship_reference(token, norm(left))):
                    yield start, end, token, self.unique(token)
                i = j
                break
            else:
                i += 1

    def replace(self, text, preferred, *, trusted=None, preserve=None):
        parts, last, prior = [], 0, None
        for start, end, token, sid in self.spans(text):
            if trusted and trusted.unique(token) != sid:
                continue
            if preserve and token == preserve[0] and sid == preserve[1]:
                prior = None
                continue
            if sid is not None and sid in preferred:
                gap = text[last:start]
                if prior != sid or gap.strip() not in {"", "、", "/", "／"}:
                    parts.extend((gap, preferred[sid]))
                prior, last = sid, end
        return "".join(parts) + text[last:]
