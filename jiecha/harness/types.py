from __future__ import annotations
from dataclasses import dataclass, field
from typing import Callable
from .budget import Budget


@dataclass(frozen=True)
class Turn:
    question: str
    now: float
    history: list
    quote: str
    cited: str
    persona: dict
    limit: int
    reply: bool


@dataclass(frozen=True)
class Scope:
    group: str
    directory: object
    speaker: object
    members: dict
    window: tuple | None
    personal: bool
    previous: str = ""
    resume: bool = False
    quoted_question: str = ""
    quoted_sender: str = ""
    message_window: bool = False


@dataclass
class Services:
    """入口只能提供已绑定单群的操作，不持有桌面或发送函数。"""

    check: Callable = lambda: None
    directory: Callable | None = None
    sender: str | None = None
    gender: Callable | None = None
    latest: Callable | None = None
    stats: Callable | None = None
    consult: Callable | None = None
    media_source: Callable | None = None
    avatars: Callable | None = None
    stickers: Callable | None = None
    knowledge: Callable | None = None
    search_events: Callable | None = None
    subconscious_recall: Callable | None = None
    social_hint: Callable | None = None
    social_record: Callable | None = None
    web_search: Callable | None = None
    step: Callable | None = None
    profile_version: Callable | None = None
    profile_versions: Callable | None = None
    profiles_batch: Callable | None = None
    _default_step: Callable | None = None
    _default_profile_version: Callable | None = None
    exclude: Callable = lambda ids: set()
    subject: Callable | None = None
    speaker: object = None
    # 只来自监听器的同群入站。模型不能传消息 ID、改发言人或指定外发原文。
    request: object = None


@dataclass
class State:
    turn: Turn
    scope: Scope
    services: Services
    budget: Budget
    trace: Callable
    recent: Callable
    generate: Callable
    rows: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)
    values: dict = field(default_factory=dict)
    amount_keys: dict = field(default_factory=dict)
    versions: dict = field(default_factory=dict)
    cursors: dict = field(default_factory=dict)
    history: list = field(default_factory=list)
    stats: dict | None = None
    media: dict | None = None
    web: object = None
    lookup_status: str = ""
    recent_count: int = 0
    stop_tools: bool = False
    style: bool = False
    legal_review: str = ""
    draft_reviews: dict = field(default_factory=dict)
    recent_messages: list = field(default_factory=list)
    preloaded_profiles: dict = field(default_factory=dict)
    preloaded_member_dir: list = field(default_factory=list)
    preserve_names: bool = False
    preloaded_avatars: list = field(default_factory=list)
    preloaded_jargon: list = field(default_factory=list)
    preloaded_events: list = field(default_factory=list)
    preloaded_roster: list = field(default_factory=list)
    preloaded_recall: list = field(default_factory=list)
    scene: str = "casual"
    social_hints: dict = field(default_factory=dict)

    @property
    def focus(self):
        return list(self.scope.members.values())

    def check(self):
        self.services.check()
        if not self.versions:
            return
        api = self.services
        if (
            api.profile_versions
            and api._default_profile_version is not None
            and api.profile_version is api._default_profile_version
        ):
            latest = api.profile_versions(list(self.versions))
            for person, version in self.versions.items():
                if latest.get(person) != version:
                    from ..reasoning import Blocked

                    raise Blocked("profile_changed")
            return
        for person, version in self.versions.items():
            if api.profile_version(person) != version:
                from ..reasoning import Blocked

                raise Blocked("profile_changed")


@dataclass(frozen=True)
class ReplyResult:
    text: str
    evidence: int
    recent: int
    check: Callable
    outcome: str
