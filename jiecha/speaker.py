"""副号本轮提问人的群内身份。只接受桌面核实的发言人，不从聊天正文认领身份。"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import appellations, profiles
from .profile_samples import norm

_DIR_CACHE_LOCK = threading.Lock()
_DIR_CACHE: dict[tuple, tuple[float, object]] = {}
_DIR_CACHE_TTL = 15.0

GUIDE = """
当前提问人由系统从本条消息的发言人确定。当前请求的“我”指该提问人，你回复中的“你”也指他。
提问人和被谈论的人要分开。引用里的“我”、此前的提问人、上一条发言人和提到的名字都不能替换当前提问人。
别人纠正说“刚才说话的是某人”时，某人指之前的发言人。简短确认纠正，用第三人称提到某人，不要向纠正者复述人物画像。
优先看本轮问题和已核实的成员关系。点名询问某人时，上一轮排名、旧回答和玩笑不能作为两人是同一人的依据。
提问人未关联档案时不要猜测其身份。成员编号只供检索，不能说出编号、账号或内部标记。
"""
_CORRECTION = re.compile(
    r"(?:你)?(?:搞错|弄错|搞混|弄混|认错|认反|弄反|搞反)(?:人|对象)?了?[，,。！!\s]*"
    r"(?:刚才|刚刚|之前|上面|刚)(?:那条消息|那句|那句话|说话|提问|发言|发消息|问问题)(?:的|的人)?是"
    r"[^，,。！？?!\s]{1,24}[。！!]*"
)
_SELF = re.compile(
    r"我(?:本人|自己)?(?:在(?:这|本)?群里?)?(?:的)?(?:群聊画像|人物画像|画像|人设|性格|个人资料|基本情况|身份|名字|外号|昵称|绰号|"
    r"说话风格|说话方式|口头禅|爱好|兴趣|发言|聊天记录|历史消息|黑历史|长相|职业|年龄|生日|"
    r"是谁|叫啥|叫什么|多大|几岁|哪年|几几年|住哪|是个?什么样|是怎样|在群里是)|"
    r"我(?:在群里)?(?:一共|总共)?(?:发了多少条|发言量|的?(?:动画)?表情包?占比)|"
    r"我(?:今天|昨天|刚才|之前|以前|最近|曾经|在群里)?(?:说过|说了|提过|发过|聊过)|"
    r"(?:描述|介绍|评价|分析|总结|说说|认得|认识|记得|了解|怎么看|怎么看待)(?:一下|下|一下子)?我"
    r"(?:本人|自己)?(?:吧|吗|呢|啊|呀|呗)?(?:$|[，。！？,.!?\s])|"
    r"(?:给|帮|为)我(?:也)?(?:做|画|生成|来|写|整理)(?:一个|个|一份|份|下)?(?:人物)?画像|"
    r"我(?:的)?(?:老公|老婆|丈夫|妻子|对象|伴侣|儿子|女儿|孩子|男友|女友|男朋友|女朋友)(?:是|叫|有|呢|吗|多|在|谁|做)|"
    r"(?:分析|剖析|说说|看看|介绍|评价)(?:一下|下)?(?:这|本)?群里(?:面)?的我|"
    r"^(?:那)?我的?(?:呢|咧)[？?！!。]*$"
)


@dataclass(frozen=True)
class Speaker:
    group: str
    display: str
    person: int | None = None
    name: str = ""
    aliases: tuple = ()
    ambiguous: bool = False
    preferred: str = ""

    def prompt(self):
        data = {"本条发言人": self.display or "未知", "已关联档案": self.person is not None}
        if self.person is not None:
            data.update(成员编号=self.person, 本群名称=self.name, 同一人的称呼=self.aliases)
        if self.preferred:
            data["首选称呼"] = self.preferred
        return data

    def target_prompt(self):
        return dict(点名称呼=self.display, 成员编号=self.person, 本群名称=self.name,
                    首选称呼=self.preferred or self.name)

    def correction(self, text):
        # 单纯指正发言人时不查画像，也不把群友的说法写进身份关联。
        return bool(_CORRECTION.fullmatch(text.strip()))

    def self_request(self, text):
        # 只看新正文，引用内容由宿主结构化传入。
        return bool(_SELF.search(text.strip()))

    def introduction(self, same):
        """直接问称呼时用已核实的对应关系，上一轮回答不参与认人。"""
        if self.ambiguous:
            return "群里有不止一个人用这个称呼，你说的是哪位？"
        if same:
            return f"{self.preferred or self.display}就是你呀。"
        if self.preferred and appellations.key(self.display) != appellations.key(self.preferred):
            return f"{self.display}就是{self.preferred}。"
        names = {norm(s): s for s in (self.name, *self.aliases)}
        names.pop(norm(self.display), None)
        others = [s for s in names.values() if 0 < len(s) <= 64 and s.isprintable()
                  and s not in {"本人", "自己", "你自己", "提问人"}]
        if not others:
            return f"群里叫{self.display}，其他称呼我还没对上。"
        answer = f"{self.display}就是{others[0]}"
        if len(others) > 1:
            answer += "，群里也叫" + "、".join(others[1:3])
        return answer + "。"


_WHO = re.compile(
    r"(?:那|所以|请问|我想问一下|我想问下|你知道|告诉我)?[，,\s]*(?:你(?:刚才|刚刚)?(?:说|提到)的)?"
    r"(?:[＠@]?([^，,。！？?!\n]{1,48}?)(?:到底|究竟)?是(?:谁|哪位|哪个)|谁是[＠@]?([^，,。！？?!\n]{1,48}?))"
    r"(?:来着|呀|啊|呢|哦|嘛|吗|哇)?[？?！!。\s]*"
)


def identity_label(text):
    match = _WHO.fullmatch(text)
    if match:
        name = (match[1] or match[2]).strip().strip('“”「」‘’"').strip()
        if name not in {"我", "你", "他", "她", "它", "自己", "本人", "大家"}:
            return name
    return ""


def _usable(label):
    from .reasoning import unsafe
    return (label and len(label) <= 128 and not profiles._WECHAT_ID.search(label)
            and not unsafe(label) and norm(label) not in {"发送人未知", "所有人", "群成员", "everyone", "all"})


@dataclass(frozen=True)
class MentionScope:
    question: str
    people: tuple[Speaker, ...]


def _dir_cache_key(home, db, group):
    if db is None or home is None:
        return None
    try:
        # 仅当无未提交事务时才使用短缓存，确保同事务写入与单测隔离立即生效。
        if getattr(db, "in_transaction", False):
            return None
        row = db.execute(
            "SELECT count(*), coalesce(max(observed_at), 0) FROM members WHERE account_id='main' AND group_id=?",
            (group,),
        ).fetchone()
        arow = db.execute(
            "SELECT count(*), coalesce(max(last_seen), 0) FROM aliases WHERE account_id='main' AND group_id=?",
            (group,),
        ).fetchone()
        rrow = db.execute(
            "SELECT count(*) FROM alias_reviews WHERE group_id=?",
            (group,),
        ).fetchone()
    except Exception:
        return None
    ppath = profiles._path(Path(home))
    try:
        st = ppath.stat()
        p_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        p_sig = (0, 0)
    return (
        str(Path(home).resolve()),
        group,
        type(db).__name__,
        int(row[0]),
        int(row[1]),
        int(arow[0]),
        int(arow[1]),
        int(rrow[0]),
        p_sig,
    )


class Directory:
    """同一份本群称呼表分别解析发言人和问题中点名的人。模型推测的外号不能证明身份。"""

    def __new__(cls, home, db, group):
        key = _dir_cache_key(home, db, group)
        if key is not None:
            now = time.monotonic()
            with _DIR_CACHE_LOCK:
                hit = _DIR_CACHE.get(key)
                if hit is not None and now - hit[0] < _DIR_CACHE_TTL:
                    return hit[1]
        inst = super().__new__(cls)
        inst._cache_key = key
        inst._initialized = False
        return inst

    def __init__(self, home, db, group):
        if getattr(self, "_initialized", False):
            return
        self.group = group
        self.roster = profiles._roster(db, group)
        stored = profiles._stored(home, group) if self.roster else {}
        index = profiles._index(self.roster, stored)
        trusted, labels, preferred, member_nicks, genders = {}, {}, {}, {}, {}
        for sid, member in self.roster.items():
            row = stored.get(sid)
            fixed = profiles._fixed(row)
            trusted[sid] = [s.strip() for s in (*profiles._labels(fixed), *member["aliases"]) if _usable(s)]
            fields, _ = profiles._document(db, group, sid, row, index, fields_only=("name", "nicknames", "gender"))
            nicknames = [n for n in profiles._names(fields["nicknames"]).values() if _usable(n) and n != sid]
            labels[sid] = list(dict.fromkeys(x for x in (*nicknames, fields["name"], *trusted[sid])
                                              if _usable(x) and x != sid))
            if nicknames and _usable(nicknames[0]):
                preferred[sid] = nicknames[0]
            member_nicks[sid] = tuple(nicknames)
            genders[sid] = fields["gender"] if fields["gender"] in ("男", "女") else ""
        self.verified = appellations.Index(trusted)
        # 画像推测的叫法只参与候选检索和消歧，不能把正文里的普通词直接改成另一个人。
        self.index = appellations.Index(labels, prefixes=trusted)
        self.address = appellations.Index(trusted, prefixes=trusted)
        self.preferred = {sid: name for sid, name in preferred.items()
                          if self.index.unique(appellations.key(name)) == sid}
        self.names = {sid: tuple(n for n in values if self.index.unique(appellations.key(n)) == sid)
                      for sid, values in labels.items()}
        self.nicknames = member_nicks
        self.genders = genders
        self._initialized = True
        key = getattr(self, "_cache_key", None)
        if key is not None:
            with _DIR_CACHE_LOCK:
                if len(_DIR_CACHE) >= 32:
                    _DIR_CACHE.pop(next(iter(_DIR_CACHE)))
                _DIR_CACHE[key] = (time.monotonic(), self)

    def _person(self, sid, display):
        member = self.roster[sid]
        names = self.names[sid]
        name = member["name"] if member["name"] in names else display
        return Speaker(self.group, display, member["person_id"], name, names[:8],
                       preferred=self.preferred.get(sid, ""))

    def lookup(self, display):
        if not _usable(display):
            return Speaker(self.group, "")
        key = appellations.key(display)
        sid = self.verified.unique(key)
        if sid is None:
            return Speaker(self.group, display, ambiguous=bool(self.verified.owners.get(key)))
        return self._person(sid, display)

    def sender(self, sender):
        return self.lookup(sender[8:].strip() if sender.startswith("display:") else "")

    def targets(self, text):
        result = {}
        for start, end, key, sid in self.index.spans(text):
            display = text[start:end]
            if sid is None:
                result[key] = Speaker(self.group, display, ambiguous=True)
            elif self.verified.unique(key) == sid or key in self.index.derived:
                # 允许由已核实名册派生的长称呼。仅画像推测的称呼仍需原文复核。
                result.setdefault(sid, self._person(sid, display))
        return list(result.values())

    def possibilities(self, text):
        """短称呼仅供模型消歧，不能用于入站认人或改写输出。保留长称呼的占位。"""
        options = {}
        for start, end, token, sid in self.index.spans(text, potential=True):
            if (sid is not None and self.verified.unique(token) == sid and
                    self.preferred.get(sid) and appellations.key(self.preferred[sid]) == token):
                options.setdefault(sid, self._person(sid, text[start:end]))
        return list(options.values())

    def mention_source(self, text):
        """只供按本人原文查提及。短称呼候选不解锁画像、成员资料或身份替换。"""
        people = {}
        for p in self.targets(text) + self.possibilities(text):
            if not p.person or p.ambiguous or self.lookup(p.display).person != p.person:
                return None
            people.setdefault(p.person, p)
        if 1 <= len(people) <= 2:
            return MentionScope(text, tuple(people.values()))

    def subject(self, text, label):
        if label:
            exact = self.lookup(label)
            if exact.person is not None or exact.ambiguous:
                return exact
        hits = self.targets(text)
        if len(hits) == 1:
            return hits[0]

    def render(self, text, *, identifying=None):
        # 核对称呼时保留被解释的唯一群名片，日常称呼继续按首选外号渲染。
        preserve = None
        if (identifying and identifying.group == self.group and identifying.person
                and self.lookup(identifying.name).person == identifying.person):
            key = appellations.key(identifying.name)
            preserve = key, self.verified.unique(key)
        return self.index.replace(text, self.preferred, trusted=self.address, preserve=preserve)


def resolve(home, db, group, sender):
    return Directory(home, db, group).sender(sender)
