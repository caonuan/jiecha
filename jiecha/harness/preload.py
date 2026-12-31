"""首轮零大模型调用预加载：近聊、群黑话/事件/群像、潜意识闪回、提及画像、微信头像、表情包与引用媒体。"""
from __future__ import annotations

import json
import re
import threading

from .. import media_query, reasoning as r, safety, voice
from . import context, evidence, policy

_QUOTE_SUFFIX = re.compile(r"(?:（引用[^（）]{1,48}）|（附引用，已省略引文）)$")
_SHORT_ASSISTANT_WINDOW = 1800
_AVATAR_CUE = re.compile(
    r"头像|头象|换头|服饰|衣服|穿搭|长啥样|帅不帅|好不好看|颜值|照片|打分|脸|表情包|萌|可爱|配饰|手里|背景|你自己|你是谁"
)
_MEMBER_DIR_CUE = re.compile(
    r"(?:网名|微信名|微信昵称|群昵称|群名片|昵称|外号|绰号|名册|名单|花名册|成员(?:列表|表|信息)?|"
    r"(?:每个|所有|全部|全群|各位|大家|哪些|都有哪些|几个|多少个?).{0,8}(?:群友|成员|人)|"
    r"(?:群里|本群)(?:都有谁|有哪些人|有谁|几个人|多少人|各[自位])|"
    r"(?:群友|成员|大家).{0,10}(?:性别|男[的女]|女[的男]|叫[啥什么]))"
)
_EXACT_NAME_QUERY = re.compile(r"网名|微信名|微信昵称|群昵称|群名片|昵称|外号|绰号|叫什么名|叫啥名")
# 按群维护量化滑动锚点（起始消息 id、时间戳与正文前缀）：新消息在 45..60 行内单调追加，
# 超出上限再整批前推 15 行，既严守行/字数上限又保持 >90% KV-Cache 前缀命中。
_ANCHOR_LOCK = threading.Lock()
_RECENT_ANCHORS: dict[str, tuple[object, int, str]] = {}
_ANCHOR_STEP_ROWS = 15
_ANCHOR_STEP_CHARS = 900


def recent(s, *, scene_limit=0, include_assistant_since=None):
    def checked(rows):
        for row in rows:
            evidence.validate_scope(s, row)
            yield row

    def latest(**kwargs):
        return checked(s.services.latest(**kwargs))

    def read(window):
        rows = r._recent(checked(inbox), s.turn.now, window, latest if s.services.latest else None)
        return [
            row for row in rows
            if not row.get("assistant")
            or (include_assistant_since is not None and include_assistant_since <= row["timestamp"] <= s.turn.now)
        ]

    inbox = list(s.recent())
    window = s.scope.window
    rows = read(window)
    # 跨日问事件时双向保留现场：哪怕指定时段内消息很密，也须读取最新现场，避免漏掉今天刚发的复述或改口。
    if window and not s.scope.message_window and scene_limit > 0:
        start, end = window
        try:
            outside = [row for row in read(None) if not start <= row["timestamp"] < end]
        except (r.InvalidSource, PermissionError):
            raise
        except Exception:
            return rows
        rows = outside + rows
    return rows


def _clean_recent(rows):
    cleaned = []
    for row in rows:
        text = (row.get("content") or "").strip()
        if not text or r.unsafe(text) or safety.untrusted(text):
            continue
        if safety.violation(text) == "sensitive":
            text = safety.redact(text)
        elif safety.violation(text):
            continue
        if len(text) > 260:
            m = _QUOTE_SUFFIX.search(text)
            if m and len(m[0]) < 80:
                text = text[: 260 - len(m[0])] + m[0]
            else:
                text = text[:260]
        cleaned.append(dict(row, content=text))
    return cleaned


def _pick_tail(rows, count, char_budget):
    picked, used = [], 0
    for item in reversed(rows):
        cost = len(item["content"]) + 24
        if picked and (len(picked) >= count or used + cost > char_budget):
            break
        if count <= 0:
            break
        picked.append(item)
        used += cost
    picked.reverse()
    return picked, used


def preload_recent(s, *, limit=60, max_chars=4500):
    """在首轮生成前填充本群近聊，不额外调用模型。"""
    if not s.turn.reply or not s.scope.directory or not s.services.consult:
        return
    if s.scope.window and r.period_summary(s.turn.question, *s.scope.window):
        return
    try:
        # 仅在不限历史日期窗的实时群聊里带入近 30 分钟内助手自己的发言，便于接住刚聊完的梗与对象，旧历史回声仍严格排除。
        since = s.turn.now - _SHORT_ASSISTANT_WINDOW if not s.scope.window else None
        rows = recent(s, scene_limit=limit, include_assistant_since=since)
    except (r.InvalidSource, PermissionError):
        raise
    except Exception:
        return
    cleaned = _clean_recent(rows)
    if s.scope.window and not s.scope.message_window:
        start, end = s.scope.window
        in_win = [row for row in cleaned if start <= row["timestamp"] < end]
        out_win = [row for row in cleaned if not start <= row["timestamp"] < end]
        reserve = min(len(out_win), max(1, limit // 3)) if out_win else 0
        out_tail_cost = sum(len(x["content"]) + 24 for x in out_win[-reserve:]) if reserve else 0
        in_budget = max(max_chars * 2 // 3, max_chars - out_tail_cost) if reserve else max_chars
        picked_in, used_in = _pick_tail(in_win, limit - reserve, in_budget)
        picked_out, _ = _pick_tail(out_win, limit - len(picked_in), max(300, max_chars - used_in))
        picked = picked_in + picked_out
    else:
        picked, _ = _pick_tail(cleaned, limit, max_chars)
        # 仅在不限历史日期窗的实时群聊里维护/使用滑动锚点，避免 message_window 覆盖实时锚点
        if not s.scope.window:
            with _ANCHOR_LOCK:
                anchor = _RECENT_ANCHORS.get(s.scope.group)
            if anchor is not None and cleaned:
                aid, ats, aprefix = anchor
                idx = next(
                    (
                        i for i, row in enumerate(cleaned)
                        if row.get("id") == aid and row["timestamp"] == ats and row["content"][:32] == aprefix
                    ),
                    None,
                )
                if idx is not None:
                    anchored = cleaned[idx:]
                    anchored_chars = sum(len(x["content"]) + 24 for x in anchored)
                    if len(anchored) <= limit and anchored_chars <= max_chars:
                        picked = anchored
                    else:
                        step_limit = max(1, limit - _ANCHOR_STEP_ROWS)
                        step_chars = max(600, max_chars - _ANCHOR_STEP_CHARS)
                        picked, _ = _pick_tail(cleaned, step_limit, step_chars)
            if picked and picked[0].get("id") is not None:
                with _ANCHOR_LOCK:
                    _RECENT_ANCHORS[s.scope.group] = (picked[0]["id"], picked[0]["timestamp"], picked[0]["content"][:32])
                    if len(_RECENT_ANCHORS) > 64:
                        _RECENT_ANCHORS.pop(next(iter(_RECENT_ANCHORS)))
    picked.sort(key=lambda row: row["timestamp"])
    _enrich_stickers(s, picked)
    s.recent_messages = picked
    s.recent_count = len(picked)
    s.trace("recent", rows=picked, count=len(picked), preloaded=True)


def _safe_preload_text(text, *, limit=240):
    """统一清洗预加载渠道的文本，防止头像/表情/画像/群知识带入提示注入或敏感凭据。"""
    val = (text or "").strip()
    if not val or r.unsafe(val) or safety.untrusted(val):
        return ""
    issue = safety.violation(val)
    if issue == "sensitive":
        val = safety.redact(val)
        if safety.violation(val):
            return ""
    elif issue:
        return ""
    return val.strip() if limit is None else val[:limit].strip()


def _enrich_stickers(s, picked):
    """用已识别的高频动画表情语义原地补全【近期群聊】里的 [动画表情] 占位，不动数据库原文与统计。"""
    api = s.services
    if not api.stickers or not picked:
        return
    min_ts = min(row["timestamp"] for row in picked) - 330
    try:
        items = api.stickers(min_ts)
    except (r.InvalidSource, PermissionError):
        raise
    except Exception:
        return
    if not items:
        return
    used = set()
    for row in picked:
        if row.get("content") not in ("[动画表情]", "[表情]"):
            continue
        ts = row["timestamp"]
        sender = (row.get("sender_name") or "").strip().casefold()
        best = None
        for idx, st in enumerate(items):
            if idx in used:
                continue
            dt = abs(st["timestamp"] - ts)
            # 微信桌面端时间栏每 5 分钟才更新一次，容差放宽到 320 秒并优先精确同发言人+最近时间
            if dt > 320:
                continue
            st_sender = (st.get("sender") or "").strip().casefold()
            same_who = bool(st_sender and sender and st_sender == sender)
            open_who = not st_sender
            if not same_who and not open_who and dt > 45:
                continue
            score = (0 if same_who else (1 if open_who else 2), dt)
            if best is None or score < best[0]:
                best = (score, idx, st)
        if best is not None:
            _, idx, st = best
            desc = _safe_preload_text(st.get("description"), limit=80)
            if desc:
                used.add(idx)
                row["content"] = f"[动画表情：{desc}]"


def _format_profile_row(row):
    try:
        data = json.loads(row.get("content", ""))
    except (ValueError, TypeError):
        return _safe_preload_text(row.get("content", ""), limit=None)
    if not isinstance(data, dict):
        return _safe_preload_text(str(data), limit=None)
    parts = []
    fields = data.get("本群成员画像，推测仅供参考")
    if isinstance(fields, dict):
        mapping = (
            ("nicknames", "外号"),
            ("gender", "性别"),
            ("personality", "性格"),
            ("interests", "兴趣"),
            ("style", "说话风格"),
            ("background", "背景"),
        )
        for key, label in mapping:
            val = fields.get(key)
            if isinstance(val, str):
                clean_v = _safe_preload_text(val, limit=None)
                if clean_v:
                    parts.append(f"{label}：{clean_v}")
    note = data.get("管理者备注")
    if isinstance(note, str):
        clean_n = _safe_preload_text(note, limit=None)
        if clean_n:
            parts.append(f"备注：{clean_n}")
    return "\n".join(parts)


_PROFILE_PRELOAD_MAX_MEMBERS = 8
_PROFILE_PRELOAD_MAX_CHARS = 10000
_PROFILE_PRELOAD_MAX_CANDIDATES = 16
_PROFILE_RECENT_SPEAKER_ROWS = 15
_PROFILE_RECENT_MENTION_ROWS = 10
_PLACEHOLDER_SENDERS = frozenset({"群友", "群成员", "发送人未知（可能是不同人）"})


def _session_profile_candidates(s):
    """按相关度分层收集本轮会话涉及的本群成员（P1 明确点名 → P2 提问人 → P3 引用链 → P4 历史轮次 → P5 活跃近聊）。"""
    c, t = s.scope, s.turn
    d = c.directory
    bot_name = (context.rendered_persona(s).get("name") or voice.ASSISTANT_NAME).strip()
    skip_names = {voice.ASSISTANT_NAME.casefold(), bot_name.casefold()} | {x.casefold() for x in _PLACEHOLDER_SENDERS}

    ordered = []
    seen = set()
    core_pids = set()

    def add(person, *, core=False):
        if (
            not person
            or not person.person
            or person.ambiguous
            or person.group != c.group
        ):
            return
        pid = person.person
        if core:
            core_pids.add(pid)
        if pid in seen or len(ordered) >= _PROFILE_PRELOAD_MAX_CANDIDATES:
            return
        seen.add(pid)
        ordered.append(person)

    def add_text(text, *, core=False):
        if not isinstance(text, str) or not text.strip():
            return
        for p in d.targets(text):
            add(p, core=core)

    def add_display(raw):
        name = (raw or "").strip()
        if not name or name.casefold() in skip_names:
            return
        add(d.lookup(name))

    # P1: 当前提问显式点名的所有成员（取消 [:2] 限制；个人自问场景下也补扫提问里提到的其他群友）
    for person in s.focus:
        add(person, core=True)
    add_text(t.question, core=True)

    # P2: 当前提问人本人
    if c.speaker:
        add(c.speaker)

    # P3: 引用链路涉及的人（引用群友消息的作者/引文提及者、引用助手旧答的原提问人及原问/旧答提及者）
    if t.cited:
        try:
            cited = json.loads(t.cited)
        except (ValueError, TypeError):
            cited = None
        if isinstance(cited, dict):
            add_display(cited.get("作者"))
            add_text(cited.get("原文"))
        else:
            add_text(t.cited)
    if c.quoted_sender:
        add_display(c.quoted_sender)
    if c.quoted_question:
        add_text(c.quoted_question)
    if t.quote:
        add_text(t.quote)

    # P4: 近期多轮连续对话历史（含用户与助手回复）中提及的成员
    for msg in reversed(t.history[-6:]):
        if isinstance(msg, dict):
            add_text(msg.get("content", ""))
    if c.previous:
        add_text(c.previous)

    # P5: 近期活跃群聊窗口的参与者（优先最近发言人，其次近期消息正文里被提及的人）
    if s.recent_messages:
        non_bot = [row for row in s.recent_messages if not row.get("assistant")]
        for row in reversed(non_bot[-_PROFILE_RECENT_SPEAKER_ROWS:]):
            add_display(row.get("sender_name"))
        for row in reversed(non_bot[-_PROFILE_RECENT_MENTION_ROWS:]):
            add_text(row.get("content", ""))

    return ordered, core_pids


def _profile_label(person, *, is_speaker=False, is_core=False):
    label = person.preferred or person.display or person.name
    if person.name and person.name != label:
        label = f"{label}({person.name})"
    if is_speaker:
        label += "（当前提问人）"
    elif is_core:
        label += "（本轮提及）"
    return label


def preload_profiles(s):
    """首轮按相关度分层预加载本轮会话涉及成员的完整画像（批量单次读取，最多 8 人 / ~1 万字，支持带时间词提问）。"""
    c, t, api = s.scope, s.turn, s.services
    if not t.reply or not c.directory or not api.step:
        return
    if policy._CREDENTIAL_QUERY.search(t.question):
        return

    use_batch = (
        api.profiles_batch is not None
        and api._default_step is not None
        and api.step is api._default_step
        and (
            api.profile_version is None
            or (api._default_profile_version is not None and api.profile_version is api._default_profile_version)
        )
    )

    if use_batch:
        candidates, core_pids = _session_profile_candidates(s)
    else:
        candidates = [p for p in s.focus if p and p.person and not p.ambiguous and p.group == c.group]
        core_pids = {p.person for p in candidates}
    if not candidates:
        return

    speaker_pid = c.speaker.person if c.speaker and c.speaker.person and not c.speaker.ambiguous else None
    total_chars = 0

    def accept(person, rows, stamp):
        nonlocal total_chars
        for row in rows:
            evidence.validate_scope(s, row)
            if row.get("kind") != "profile":
                continue
            if row.get("person", person.person) != person.person:
                raise r.InvalidSource("profile_scope_mismatch")
            summary = _format_profile_row(row)
            if not summary:
                continue
            if len(s.preloaded_profiles) >= _PROFILE_PRELOAD_MAX_MEMBERS:
                return False
            if (
                person.person not in core_pids
                and total_chars > 0
                and total_chars + len(summary) > _PROFILE_PRELOAD_MAX_CHARS
            ):
                return True
            label = _profile_label(
                person,
                is_speaker=(speaker_pid is not None and person.person == speaker_pid),
                is_core=(person.person in core_pids),
            )
            if label not in s.preloaded_profiles:
                s.preloaded_profiles[label] = summary
                total_chars += len(summary)
                if stamp is not None:
                    s.versions[person.person] = stamp
        return len(s.preloaded_profiles) < _PROFILE_PRELOAD_MAX_MEMBERS

    if use_batch:
        try:
            rows_by_pid, stamps = api.profiles_batch([p.person for p in candidates])
        except (r.InvalidSource, PermissionError):
            raise
        except Exception as exc:
            s.trace("preload_error", source="profiles", error_type=type(exc).__name__)
            return
        for person in candidates:
            row = rows_by_pid.get(person.person)
            if not row:
                continue
            stamp = stamps.get(person.person) if api.profile_version else None
            if not accept(person, [row], stamp):
                break
        return

    for person in candidates:
        if len(s.preloaded_profiles) >= _PROFILE_PRELOAD_MAX_MEMBERS:
            break
        try:
            stamp = api.profile_version(person.person) if api.profile_version else None
            rows, _ = api.step(
                command={"action": "profile", "person": person.person},
                question=t.question,
                now=t.now,
                window=None,
                visible=set(),
                targets=[person],
                hint="",
                dated=set(),
            )
        except (r.InvalidSource, PermissionError):
            raise
        except Exception as exc:
            s.trace("preload_error", source="profiles", error_type=type(exc).__name__)
            break
        if not accept(person, rows, stamp):
            break


def preload_member_directory(s):
    """提问涉及全群名册/网名/群昵称/外号/集体性别时，按需注入本群公开名册与已核验性别（0 模型调用，不暴露真实姓名或微信号）。"""
    c, t, api = s.scope, s.turn, s.services
    d = c.directory
    if not t.reply or not d or not api.consult or c.window:
        return
    if not _MEMBER_DIR_CUE.search(t.question):
        return
    roster = getattr(d, "roster", None)
    if not isinstance(roster, dict) or not roster:
        return
    if _EXACT_NAME_QUERY.search(t.question):
        s.preserve_names = True
    d_nicks = getattr(d, "nicknames", None) or {}
    d_genders = getattr(d, "genders", None) or {}

    focus_pids = {p.person for p in s.focus if p.person is not None}
    speaker_pid = c.speaker.person if c.speaker and c.speaker.person is not None else None
    recent_rank = {}
    for idx, row in enumerate(reversed(s.recent_messages)):
        if row.get("assistant"):
            continue
        sn = (row.get("sender_name") or "").strip()
        if sn:
            p = d.lookup(sn)
            if p.person is not None and p.person not in recent_rank:
                recent_rank[p.person] = idx
    active_rank = {}
    for idx, item in enumerate(s.preloaded_roster):
        nm = (item.get("name") or "").strip()
        if nm:
            p = d.lookup(nm)
            if p.person is not None and p.person not in active_rank:
                active_rank[p.person] = idx

    def sort_key(pair):
        sid, info = pair
        pid = info.get("person_id")
        if pid in focus_pids:
            return (0, pid or 0)
        if pid is not None and pid == speaker_pid:
            return (1, pid)
        if pid in recent_rank:
            return (2, recent_rank[pid])
        if pid in active_rank:
            return (3, active_rank[pid])
        return (4, pid or 0)

    entries = []
    for sid, info in sorted(roster.items(), key=sort_key):
        acct = _safe_preload_text(info.get("account_name"), limit=36)
        gnick = _safe_preload_text(info.get("group_nickname"), limit=36)
        if not acct and not gnick:
            fallback = _safe_preload_text(info.get("name"), limit=36)
            if fallback and not re.fullmatch(r"成员\s*\d+", fallback):
                acct = fallback
        raw_nicks = d_nicks.get(sid, ())
        nicks = []
        seen_n = {acct.casefold(), gnick.casefold()} - {""}
        for raw_n in raw_nicks:
            cn = _safe_preload_text(raw_n, limit=24)
            if cn and cn.casefold() not in seen_n:
                seen_n.add(cn.casefold())
                nicks.append(cn)
        if not acct and not gnick and not nicks:
            continue
        raw_gender = d_genders.get(sid, "")
        gender = raw_gender if raw_gender in ("男", "女") else "未确认"
        parts = []
        if acct:
            parts.append(f"网名「{acct}」")
        if gnick and gnick != acct:
            parts.append(f"群昵称「{gnick}」")
        elif gnick and not acct:
            parts.append(f"群昵称「{gnick}」")
        if nicks:
            parts.append("外号：" + "、".join(nicks[:4]))
        parts.append(f"性别：{gender}")
        entries.append("｜".join(parts))
        if len(entries) >= 40:
            break
    if entries:
        s.preloaded_member_dir = entries
        s.trace("member_dir", count=len(entries), preserve_names=s.preserve_names)


def preload_avatars(s):
    """首轮零延迟预加载已采集的高清微信头像描述（<2ms，0 模型调用）。"""
    c, t, api = s.scope, s.turn, s.services
    if not t.reply or not api.avatars or not api.consult:
        return
    try:
        data = api.avatars()
    except (r.InvalidSource, PermissionError):
        raise
    except Exception:
        return
    if not isinstance(data, dict):
        return
    bot_name = (context.rendered_persona(s).get("name") or voice.ASSISTANT_NAME).strip()
    d = c.directory
    items = []
    self_desc = _safe_preload_text(data.get("self"), limit=220)
    if self_desc:
        items.append((f"{bot_name}(我)的头像", self_desc))

    members = data.get("members") or []
    if not members:
        s.preloaded_avatars = items
        return

    resolved = []
    for entry in members:
        desc = _safe_preload_text(entry.get("description"), limit=220)
        if not desc:
            continue
        names = [n.strip() for n in (entry.get("sender"), *(entry.get("aliases") or ()))
                 if isinstance(n, str) and n.strip()]
        if not names:
            continue
        pid = None
        label = names[0]
        keys = {n.casefold() for n in names}
        if d:
            for n in names:
                p = d.lookup(n)
                if p.person is not None:
                    pid = p.person
                    label = p.preferred or p.display or n
                    if p.name and p.name != label:
                        label = f"{label}({p.name})"
                    for x in (p.preferred, p.display, p.name, *p.aliases):
                        if x:
                            keys.add(x.strip().casefold())
                    break
        resolved.append((pid, label, keys, desc))

    cue_text = "\n".join([
        t.question, t.quote, t.cited,
        *(row.get("content", "") for row in s.recent_messages[-6:]),
    ])
    avatar_topic = bool(_AVATAR_CUE.search(cue_text))

    wanted_pids = {p.person for p in s.focus if p.person is not None}
    wanted_names = {
        x.strip().casefold()
        for p in s.focus
        for x in (p.preferred, p.display, p.name)
        if x
    }
    if c.speaker:
        if c.speaker.person is not None:
            wanted_pids.add(c.speaker.person)
        for x in (c.speaker.preferred, c.speaker.display, c.speaker.name):
            if x:
                wanted_names.add(x.strip().casefold())
    recent_tail_text = "\n".join(row.get("content", "") for row in s.recent_messages[-3:]).casefold()
    if recent_tail_text:
        for pid, _label, keys, _desc in resolved:
            if any(len(k) >= 2 and k in recent_tail_text for k in keys):
                if pid is not None:
                    wanted_pids.add(pid)
                wanted_names.update(keys)
    if avatar_topic:
        for row in s.recent_messages[-15:]:
            if not row.get("assistant"):
                sn = (row.get("sender_name") or "").strip()
                if sn:
                    wanted_names.add(sn.casefold())
                    if d and (p := d.lookup(sn)).person is not None:
                        wanted_pids.add(p.person)

    picked = []
    seen_key = set()

    def add(entry):
        pid, label, keys, desc = entry
        dedup = ("pid", pid) if pid is not None else ("lbl", label.casefold())
        if dedup in seen_key:
            return
        seen_key.add(dedup)
        picked.append((f"{label}的头像", desc))

    for entry in resolved:
        pid, label, keys, desc = entry
        if (pid is not None and pid in wanted_pids) or (keys & wanted_names):
            add(entry)
    if avatar_topic and len(picked) < 10:
        for entry in resolved:
            if len(picked) >= 10:
                break
            add(entry)

    s.preloaded_avatars = items + picked[:10]


def preload_knowledge(s):
    """首轮零延迟预加载本群已沉淀黑话与近10天有效事件动态（<2ms，0 模型调用）。"""
    c, t, api = s.scope, s.turn, s.services
    if not t.reply or not api.knowledge or not api.consult:
        return
    try:
        data = api.knowledge(t.now)
    except (r.InvalidSource, PermissionError):
        raise
    except Exception:
        return
    if not isinstance(data, dict):
        return
    s.preloaded_jargon = [
        item for item in (data.get("jargon") or [])[:12]
        if _safe_preload_text(item.get("term"), limit=40) and _safe_preload_text(item.get("meaning"), limit=80)
    ]
    if not c.message_window:
        s.preloaded_events = [
            item for item in (data.get("events") or [])[:8]
            if _safe_preload_text(item.get("topic"), limit=40) and _safe_preload_text(item.get("summary"), limit=120)
        ]
        s.preloaded_roster = [
            item for item in (data.get("roster") or [])[:15]
            if _safe_preload_text(item.get("name"), limit=40) and _safe_preload_text(item.get("tagline"), limit=60)
        ]


def preload_recall(s):
    """首轮零大模型调用的潜意识向量闪回：并行低延迟捞出近聊 60 条之外的高相关旧梗/旧事。"""
    c, t, api = s.scope, s.turn, s.services
    if not t.reply or not c.directory or not api.subconscious_recall or not api.consult:
        return
    if c.message_window or c.window:
        return
    parts = [t.question]
    if t.cited:
        try:
            cited_obj = json.loads(t.cited)
            if cited_obj.get("原文"):
                parts.append(str(cited_obj["原文"])[:80])
        except (ValueError, TypeError):
            pass
    elif t.quote:
        parts.append(t.quote[:60])
    query = " ".join(p.strip() for p in parts if p and p.strip())
    if len(re.sub(r"[\s，,。！？!?~～]+", "", query)) < 4:
        return
    exclude_ids = {row.get("id") for row in s.recent_messages if row.get("id") is not None}
    try:
        rows = api.subconscious_recall(query, t.now, exclude_ids)
    except (r.InvalidSource, PermissionError):
        raise
    except Exception:
        return
    cleaned = []
    for row in (rows or [])[:3]:
        evidence.validate_scope(s, row)
        text = (row.get("content") or "").strip()
        if not text or r.unsafe(text) or safety.untrusted(text) or safety.violation(text, request=True):
            continue
        cleaned.append(dict(row, content=text[:160]))
    s.preloaded_recall = cleaned
    if cleaned:
        s.trace("subconscious_recall", count=len(cleaned))


def prepare_social(s):
    """判定当前场景气氛并加载防复读词表与短期态度惯性（<2ms，0 模型调用）。"""
    from .. import social
    c, t, api = s.scope, s.turn, s.services
    if not t.reply or not api.consult:
        return
    s.scene = social.classify_scene(
        t.question, cited=t.cited, quote=t.quote,
        window=c.window, message_window=c.message_window,
    )
    if api.social_hint:
        speaker_key = ""
        if c.speaker:
            speaker_key = str(c.speaker.person or c.speaker.preferred or c.speaker.display or "")
        exclude_names = []
        for p in (*s.focus, *((c.speaker,) if c.speaker else ())):
            for nm in (p.preferred, p.display, p.name):
                if nm:
                    exclude_names.append(nm)
        for item in s.preloaded_roster:
            if item.get("name"):
                exclude_names.append(item["name"])
        if api.request is not None:
            api.request._social_ctx = (c.group, speaker_key, t.question, s.scene, bool(t.quote))
        try:
            s.social_hints = api.social_hint(
                speaker_key, t.question, t.now, scene=s.scene, turns=t.history,
                exclude_names=exclude_names, quoted_bot=bool(t.quote),
            ) or {}
        except TypeError:
            try:
                s.social_hints = api.social_hint(
                    speaker_key, t.question, t.now, scene=s.scene, turns=t.history,
                ) or {}
            except (r.InvalidSource, PermissionError):
                raise
            except Exception:
                s.social_hints = {}
        except (r.InvalidSource, PermissionError):
            raise
        except Exception:
            s.social_hints = {}


def preload_media(s):
    """明确引用了图片/视频或刚补发附件时，首轮直接取画面观察，省掉一轮工具调用。"""
    t, c, api = s.turn, s.scope, s.services
    if not api.media_source or s.media is not None:
        return
    req = api.request
    has_after = bool(req and req.media_after)
    if not media_query.quoted(t.cited) and not has_after:
        return
    _fetch_media(s)


def _fetch_media(s):
    t, c, api = s.turn, s.scope, s.services
    req = api.request
    extra = {}
    if req and req.media_after:
        if (t.cited or t.quote or req.sender != api.sender or req.ambiguous
                or len(req.media_after) != 1 or req.media_after[0][0] not in req.merged):
            raise r.InvalidSource("media_attachment")
        extra["attachment"] = (req.sender, *req.media_after[0])
    obs = api.media_source(
        core=t.question,
        cited=t.cited,
        history=t.history,
        root=t.history[-2]["content"] if len(t.history) >= 2 else "",
        directory=c.directory,
        now=t.now,
        window=c.window,
        trace=s.trace,
        **extra,
    )
    s.media = obs or {"状态": "本轮没有可核实画面", "材料": []}
    if not any(m.get("观察") for m in s.media.get("材料", ())):
        s.trace("media_match", status="ambiguous" if "多条" in s.media.get("状态", "") else "missing")
    s.data["media"] = s.media
    return format_media(s.media)


def format_media(obs):
    if not obs:
        return "（没有找到可用的图片或视频画面）"
    items = obs.get("材料") or []
    if not items:
        return obs.get("状态") or "（没有找到可用的图片或视频画面）"
    lines = []
    for i, item in enumerate(items, 1):
        who = item.get("作者") or item.get("引用署名") or ""
        ts = item.get("时间") or ""
        kind = item.get("类型") or "媒体"
        desc = item.get("观察") or item.get("状态") or "暂无识别结果"
        prefix = f"[{kind}{i}" + (f" · {ts}" if ts else "") + (f" · {who}" if who else "") + "]"
        lines.append(f"{prefix} {desc}")
    return "\n".join(lines)
