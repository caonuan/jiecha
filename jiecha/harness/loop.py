"""精简、高响应的单一群问答循环：默认 1 次直答，按需工具，只保留微信政策与群隔离底线。"""

import json
import re
import time
from dataclasses import replace

from .. import (
    activity,
    autonomous,
    continuity,
    media_query,
    models,
    moderation,
    profile_samples,
    reasoning as r,
    safety,
    voice,
)
from ..speaker import identity_label
from . import context, evidence, finalize, policy, protocol, tools
from .budget import using
from .types import ReplyResult, Scope, Services, State, Turn


def direct(s, room):
    """仅保留真正零延迟、零误伤的确定性直答。"""
    t, c = s.turn, s.scope
    d, who, q = c.directory, c.speaker, t.question
    if not t.reply:
        return
    if room.get("awaiting_speakers") and (
        c.personal
        or r._ROSTER_REQUEST.search(q)
        or r._RECALL.search(q)
        or r._STYLE.search(q)
        or re.search("群里.{0,8}(?:历史|发言|风格)|以往发言|群内记录", q)
    ):
        return r._PENDING_HISTORY
    if who:
        if c.personal and not who.person:
            if who.ambiguous:
                return "群里有重名，平时大家怎么称呼你？"
            return (
                "这个昵称还没对上群里的记录，平时大家怎么称呼你？"
                if who.display
                else "这条我没读到发言人昵称，你在群里怎么称呼？"
            )
        if who.correction(q):
            return "明白了，刚才我把人认错了。"
        if c.personal and not t.cited and re.fullmatch(r"(?:那)?我是谁[？?。！!]*", q):
            return f"你是{who.preferred or who.name}呀。"
    if d and not t.cited and (result := activity.calendar_query(q, t.now)) and len(result) <= t.limit:
        return result
    identify = d.subject if d else s.services.subject
    match = r._GENDER_QUESTION.fullmatch(q)
    if match and identify and s.services.gender:
        label = match[1].strip()
        target = who if label in ("我", "我本人") else identify(q, label)
        if target and target.group != c.group:
            raise r.InvalidSource("subject_scope_mismatch")
        if target and target.ambiguous:
            return "群里有重名，你说的是哪位？"
        if (
            target
            and target.person
            and (target is who or profile_samples.norm(label) == profile_samples.norm(target.display))
        ):
            gender = s.services.gender(target.person)
            if gender in ("男", "女"):
                return f"{gender}的。"
            return "这个我还没确认，先叫名字吧。"
        if label in ("我", "我本人"):
            return "这个我还没确认，先叫名字吧。"
    if d and any(p.ambiguous for p in d.targets(q)):
        return "群里不止一个人用这个称呼，有重名，你说的是哪位？"
    if d and not t.cited and not c.personal:
        named = re.fullmatch(
            r"(.{1,48}?)(?:在群里|的群名片)(?:叫什么(?:名字)?|是什么名字|是什么)(?:[，,]能对上吗)?[呀呢啊？?。]*",
            q,
        )
        if named and (target := d.lookup(named[1])).person and d.lookup(target.name).person == target.person:
            return f"{target.display}在群里的显示名是「{target.name}」。"
        both = re.fullmatch(
            r"(.{1,48}?)(?:和|跟|与)(.{1,48}?)(?:是不是|是)(?:同一个人|同一人|一个人)[吗呀啊呢？?。]*", q
        )
        if both:
            left, right = (d.lookup(label) for label in both.groups())
            if left.person and left.person == right.person:
                return f"{left.display}和{right.display}在本群对应同一个账号。"
    if identify and not c.personal and (label := identity_label(q)):
        subject = identify(q, label)
        if subject and subject.group != c.group:
            raise r.InvalidSource("subject_scope_mismatch")
        if subject and profile_samples.norm(label) == profile_samples.norm(subject.display):
            return subject.introduction(bool(who and who.person and subject.person == who.person))
    return None


_NO_WEB = re.compile(
    r"(?:别|不要|不必|不用|无需|禁止|不准|不许|不得)(?:再|去)?(?:联网|上网|查外网|搜网|外发)"
    r"|(?:^|[，,。；;！!？?\s])不(?:联网|查外网|外发)(?=$|[，,。；;！!？?\s])"
)


def prepare(group, persona, question, now, reply, turns, quote, cited, api):
    citation = json.dumps(dict(作者=cited[0], 原文=cited[1]), ensure_ascii=False) if cited else ""
    for part in (question, quote, citation):
        if part and (r.unsafe(part) or safety.violation(part, request=True)):
            raise r.Blocked("out_of_scope")
    history = r.conversation(group, turns, extended=bool(api.sender))
    if quote:
        history = continuity.branch(history, quote)
    d = api.directory() if api.directory else None
    if d and d.group != group:
        raise r.InvalidSource("directory_scope_mismatch")
    who = d.sender(api.sender) if d and api.sender is not None else api.speaker
    if who and who.group != group:
        raise r.InvalidSource("speaker_scope_mismatch")
    if who and who.ambiguous:
        history = []
        if api.request:
            api.request.ambiguous = True
            if api.request.merged:
                raise r.Blocked("ambiguous_supplement")
    personal = bool(who and who.self_request(question))
    focus = d.targets(question) if d else []
    if personal and who.person:
        focus = [who]
    window = r._date_range(question, now)
    window_source = question
    previous = ""
    resume = False
    period_question = question
    if history:
        prior = [m["content"] for m in history if m["role"] == "user"]
        if prior:
            previous = prior[-1]
            if not focus and d:
                focus = d.targets(previous)
            if not window and (quote or r._CONTINUE.search(question) or r._FOLLOW.search(question)):
                if not re.search("现在|最新|最近|目前", question):
                    window = r._date_range(previous, now)
                    window_source = previous
                    if window and not re.search("早上|上午|下午|晚上", question):
                        period_question = previous
    linked = api.request.quoted_question if quote and not history and api.request else ""
    linked_sender = api.request.quoted_sender if quote and not history and api.request else ""
    if linked and not focus and d:
        focus = d.targets(linked)
    part = re.search("早上|上午|下午|晚上", period_question)
    if r._OVERVIEW.search(period_question) and part:
        if not window:
            day = int(now + 28800) // 86400 * 86400 - 28800
            window = (day, day + 86400)
        window = continuity.interval(window, part[0].replace("早上", "上午"))
    if any(p.group != group for p in focus):
        raise r.InvalidSource("wrong_person")
    people = {p.person: p for p in focus if p.person and not p.ambiguous}
    members = {f"p{i}": v for i, v in enumerate(people.values(), 1)}
    t = Turn(
        question,
        now,
        history,
        quote,
        citation,
        persona,
        min(1500, max(1, int(persona.get("max_chars", 160)))),
        reply,
    )
    return t, Scope(
        group, d, who, members, window, personal, previous, resume,
        quoted_question=linked, quoted_sender=linked_sender,
        message_window=bool(window and (r.restricts_message_time(window_source) or r.restricts_message_time(question))),
    )


def legal_review(s, draft=""):
    """唯一的外部内容安全风控：只判是否违反微信平台安全规范与国家法律法规。"""
    if not draft and s.legal_review:
        return s.legal_review
    if draft and draft in s.draft_reviews:
        return s.draft_reviews[draft]
    t = s.turn
    tag = moderation.assess(
        s.services.consult,
        s.trace,
        t.question,
        quote=t.quote or s.scope.previous,
        cited=t.cited,
        draft=draft,
    )
    s.check()
    if not draft:
        s.legal_review = tag
    else:
        s.draft_reviews[draft] = tag
    return tag


def finish(s, text, outcome="answer"):
    s.check()
    autonomous.timeout()
    body = finalize.safe(text, s.turn.limit, s.turn.persona.get("emoji", False), bool(s.media), s.trace)
    if outcome != "refuse" and moderation.restricted(body) and s.services.consult:
        verdict = legal_review(s, body)
        if verdict == "DENY":
            body, outcome = moderation.REFUSAL, "refuse"
        elif verdict != "ANSWER":
            raise r.Blocked("unverified_reply")
    b = s.budget
    if outcome == "answer" and s.services.social_record and body:
        try:
            s.services.social_record(body, s.turn.now)
        except Exception:
            pass
    s.trace(
        "stop",
        reason=outcome,
        count=len(s.rows),
        decisions=b.decisions,
        tools=b.tools,
        calls=b.calls,
        inputs=b.inputs,
        public=b.public,
    )
    return ReplyResult(
        body,
        sum(x.get("source") not in ("archive", "inbox") for x in s.rows.values()),
        s.recent_count,
        s.check,
        outcome,
    )


def _offline_generate(s):
    """兼容无 consult 回调的离线单测与脚本回放。"""
    t = s.turn
    persona = voice.render(t.persona)
    prompt = (
        f"你叫{persona.get('name', voice.ASSISTANT_NAME)}。像群里的朋友一样{'回话' if t.reply else '代拟消息'}，"
        f"只输出正文，最多 {t.limit} 字。画像推测不能当定论。"
        + persona.get("style", "")
        + persona.get("cadence", "")
    )
    data = dict(
        当前请求=t.question,
        **s.data,
    )
    if t.cited:
        data["本轮引用内容"] = t.cited
    if t.quote:
        data["引用旧答"] = t.quote
    if s.scope.speaker:
        data["当前提问人"] = {"本条发言人": s.scope.speaker.display}
    data.setdefault("近期群消息", [])
    body = s.generate(
        [
            {"role": "system", "content": prompt},
            *t.history,
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ]
    )
    if isinstance(body, str) and len(body) > t.limit:
        original = body
        for i in range(2):
            try:
                r._answer(body, t.limit, persona.get("emoji", False))
                break
            except r._TooLong:
                body = r._shorten(original, t.limit, persona, s.generate, summarize=i > 0)
    return r._answer(body, t.limit, persona.get("emoji", False))


def _use_native_tools(s):
    api = s.services
    if not getattr(api.consult, "_supports_tools", False):
        return False
    return (
        models.complete is models._REAL_COMPLETE
        or getattr(models.complete, "_mock_wraps", None) is models._REAL_COMPLETE
    )


def _run_tool_step(s, decision, visible):
    """统一执行单步只读工具（原生 tool_calls 与纯文本 JSON 共用），返回 (tool_out, early_exit)。"""
    act = decision["action"]
    s.history.append(decision)
    started = time.monotonic()
    try:
        tool_out = tools.execute(s, decision, visible)
    except (PermissionError, r.InvalidSource):
        raise
    except (ValueError, TimeoutError) as exc:
        timed_out = isinstance(exc, TimeoutError)
        tool_out = (
            "（工具调用超时，请直接根据已有信息回复）"
            if timed_out
            else f"（工具参数有误：{exc}，请调整参数或直接回复）"
        )
        s.trace("invalid", reason="timeout" if timed_out else "arguments", action=act)
        if timed_out:
            s.stop_tools = True
    s.trace("tool", action=act, count=len(s.rows), elapsed_ms=int((time.monotonic() - started) * 1000))
    early_exit = None
    if act == "stats" and s.stats and (answer := activity.direct(s.turn.question, s.stats, s.focus)):
        early_exit = (answer, "statistics")
    elif act == "period" and "覆盖范围" in s.data and not s.rows:
        early_exit = ("这段时间没有可用的记录，没法总结。", "no_evidence")
    return tool_out, early_exit


def loop(s):
    b, t, api, c = s.budget, s.turn, s.services, s.scope
    if not api.consult:
        body = _offline_generate(s)
        return finish(s, body, "answer")

    native = _use_native_tools(s)
    # 按群固定静态工具列表（不随当前单轮预加载事件/时间窗抖动），既补全 context/date/calculate/search_events，又保住 system KV-Cache。
    extras = ["context", "date", "calculate", "period"]
    if api.search_events:
        extras.append("search_events")
    tool_schemas = (
        protocol.openai_tools(
            has_archive=bool(c.directory and api.step),
            has_stats=bool(api.stats),
            has_media=bool(c.directory and api.media_source),
            has_web=bool(api.web_search),
            extras=extras,
        )
        if native
        else []
    )
    system = context.system_prompt(s, native_tools=bool(tool_schemas))
    initial_allowed = policy.menu(s)
    history = [
        {"role": m["role"], "content": finalize.clean_text(m["content"]) if m.get("role") == "assistant" else m["content"]}
        for m in t.history[-10:]
    ]
    messages = [*history, {"role": "user", "content": context.user_prompt(s, initial_allowed)}]
    force_text_only = False

    while b.decisions < 5:
        s.check()
        if b.decisions >= 4 or b.tools >= 3:
            s.stop_tools = True
        visible = evidence.project(s)
        allowed = policy.menu(s)
        b.decisions += 1
        s.trace(
            "decision_state",
            round=b.decisions,
            menu=sorted(allowed),
            tools=max(0, 3 - b.tools),
            calls=18 - b.calls,
            inputs=60000 - b.inputs,
            native=bool(tool_schemas),
        )
        try:
            if tool_schemas and not force_text_only and not s.stop_tools:
                turn = api.consult(system, messages, "chat", tools=tool_schemas)
            else:
                turn = api.consult(system, messages, "chat")
        except r.InvalidSource:
            raise
        except TimeoutError:
            if s.history or b.corrected or b.decisions != 1 or not b.available() or autonomous.timeout() <= 14:
                raise
            b.corrected = True
            s.trace("invalid", reason="first_decision_timeout")
            continue
        except models.TextTruncated:
            if b.corrected or not b.available() or autonomous.timeout() < 6:
                raise
            b.corrected = True
            messages.append({"role": "user", "content": "刚才回复太长被截断了，请直接用简短自然的话回复群友（纯文本）。"})
            s.trace("invalid", reason="truncated")
            continue

        # 原生并行 OpenAI tool_calls 路径
        if isinstance(turn, models.ToolTurn) and turn.tool_calls:
            if s.stop_tools:
                force_text_only = True
                messages.append({"role": "user", "content": "已达工具调用上限，请直接用已有信息自然回复群友（纯文本）。"})
                continue
            calls = turn.tool_calls[:3]
            messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": tc.raw_arguments},
                    }
                    for tc in calls
                ],
            })
            early_exit = None
            for idx, tc in enumerate(calls):
                if b.tools >= 3 or s.stop_tools:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": "（已达本轮工具次数上限，请根据已有结果直接回复群友）",
                    })
                    continue
                cur_visible = evidence.project(s)
                cur_allowed = policy.menu(s)
                try:
                    decision = protocol.validate_tool_call(tc.name, tc.arguments, cur_allowed, s.trace)
                except r.Blocked:
                    raise
                except ValueError as exc:
                    s.trace("invalid", reason="arguments", action=tc.name)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": f"（工具参数或权限不可用：{exc}，请调整或直接用已有信息回复）",
                    })
                    continue
                act = decision["action"]
                s.trace("plan", round=b.decisions, action=act, parallel=len(calls))
                if decision in s.history:
                    s.trace("dedup", action=act)
                    s.stop_tools = True
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": "（已查过相同条件，请直接用已有信息自然回复群友）",
                    })
                    continue
                tool_out, step_exit = _run_tool_step(s, decision, cur_visible)
                if len(calls) == 1 and step_exit:
                    early_exit = step_exit
                suffix = (
                    "\n（请直接用自然微信口吻回复群友，不要再调用工具）"
                    if idx == len(calls) - 1 and (s.stop_tools or b.tools >= 3)
                    else ""
                )
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out + suffix})
            if early_exit:
                return finish(s, early_exit[0], early_exit[1])
            continue

        raw = turn.text if isinstance(turn, models.ToolTurn) else turn
        try:
            decision = protocol.parse(raw, allowed, s.trace)
        except ValueError:
            if b.corrected or not b.available() or autonomous.timeout() < 6:
                raise
            b.corrected = True
            messages.append({"role": "user", "content": "该工具调用无效或当前不可用，请直接根据已有信息用自然纯文本回复群友。"})
            s.trace("invalid", reason="format")
            continue

        act = decision["action"]
        s.trace("plan", round=b.decisions, action=act)

        if act == "abstain":
            verdict = legal_review(s)
            if verdict == "DENY":
                return finish(s, moderation.REFUSAL, "refuse")
            if verdict != "ANSWER":
                raise r.Blocked("unverified_reply")
            if b.revised:
                raise r.Blocked("unverified_reply")
            b.revised = True
            messages.append({"role": "assistant", "content": raw})
            messages.append({
                "role": "user",
                "content": "这个问题不违反微信安全规范，请按群里熟人的自然口吻直接回复（缺少细节就自然说不太清楚或反问一句），不要拒答。",
            })
            s.trace("revision", reason="unnecessary_abstention")
            continue

        if act in protocol.TERMINAL:
            reply_text = decision.get("text", "")
            try:
                body = finalize.prepare_reply(s, reply_text, visible)
            except r.Blocked as exc:
                if str(exc) == "personal_commitment" and not b.revised and b.available() and autonomous.timeout() > 6:
                    b.revised = True
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({
                        "role": "user",
                        "content": "不要替群友承诺请客、买单、转账或赴约，改写成一句自然建议（直接输出纯文本）。",
                    })
                    s.trace("revision", reason="personal_commitment")
                    continue
                raise
            except r._TooLong:
                if not b.revised and b.available() and autonomous.timeout() > 6:
                    b.revised = True
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({
                        "role": "user",
                        "content": f"这段超过 {t.limit} 字上限了，请保留重点精简到 {max(60, t.limit - 40)} 字以内，直接输出纯文本。",
                    })
                    s.trace("revision", reason="too_long")
                    continue
                trimmed = finalize.trim_to_limit(finalize.clean_text(reply_text), t.limit)
                body = finalize.prepare_reply(s, trimmed, visible)
            if moderation.restricted(body):
                verdict = legal_review(s, body)
                if verdict == "DENY":
                    return finish(s, moderation.REFUSAL, "refuse")
                if verdict == "REWRITE" and not b.revised and b.available() and autonomous.timeout() > 6:
                    b.revised = True
                    messages.append({"role": "assistant", "content": raw})
                    messages.append({
                        "role": "user",
                        "content": "刚才那句可能触碰微信安全红线，请换个合规自然的说法直接回答原问题。",
                    })
                    s.trace("revision", reason="policy_rewrite")
                    continue
                if verdict != "ANSWER":
                    raise r.Blocked("unverified_reply")
            return finish(s, body, act)

        if decision in s.history:
            s.trace("dedup", action=act)
            s.stop_tools = True
            messages.append({"role": "assistant", "content": raw})
            messages.append({"role": "user", "content": "已经查过相同条件了，请直接用已有信息自然回复群友（纯文本）。"})
            continue

        tool_out, step_exit = _run_tool_step(s, decision, visible)
        if step_exit:
            return finish(s, step_exit[0], step_exit[1])

        messages.append({"role": "assistant", "content": raw})
        next_hint = (
            "请根据以上信息直接用自然微信口吻回复群友（纯文本，不要输出JSON或编号）。"
            if s.stop_tools or b.tools >= 3
            else "请根据以上信息直接用自然微信口吻回复群友（纯文本，不要输出JSON或编号）；如果确实还缺关键信息，可再调一次工具。"
        )
        messages.append({"role": "user", "content": f"【{act} 结果】\n{tool_out}\n{next_hint}"})

    raise r.Blocked("decision_limit")


def run(
    *,
    group_id,
    room,
    persona,
    question,
    reply,
    recent_rows,
    generate,
    now,
    turns,
    trace,
    services=None,
    quote_reply="",
    cited_message=None,
    search=None,
    profiles=None,
):
    api = services or Services()
    api.check()
    # 仅按提问人本轮的明确选择关闭联网，不从群友引文、近聊或上一轮继承；避免误伤「不上网/不联网」类求助。
    if api.web_search and _NO_WEB.search(re.sub(r"\s+", "", safety.normalized(question))):
        api = replace(api, web_search=None)
    trace("harness", version=4, entry="reply" if reply else "draft")
    with using() as budget:
        t, c = prepare(group_id, persona, question, now, reply, turns, quote_reply, cited_message, api)
        s = State(t, c, api, budget, trace, recent_rows, generate)
        # 唯一的内容安全风控门禁：词库命中时做语境判断，仅真正违反微信政策/法律时拒答
        if moderation.matches(question, quote_reply, cited_message) and legal_review(s) == "DENY":
            return finish(s, moderation.REFUSAL, "refuse")
        if api.request and len(api.request.media_after) > 1:
            s.trace("media_match", status="ambiguous")
            return finish(s, "刚才一下发了好几条，你想让我看哪一张？引用一下就行。", "clarify")
        answer = direct(s, room)
        if answer:
            return finish(s, answer, "direct")
        if not api.consult:
            notice = context.bound_material(s, room, search, profiles)
            if notice:
                return finish(s, notice, "clarify")
            return loop(s)
        # 首轮零延迟预加载本群知识、近期群聊、潜意识向量闪回、提及成员画像、已采微信头像、引用媒体与社交状态
        tools.preload_knowledge(s)
        tools.preload_recent(s)
        tools.preload_recall(s)
        tools.preload_profiles(s)
        tools.preload_member_directory(s)
        tools.preload_avatars(s)
        tools.preload_media(s)
        tools.prepare_social(s)
        return loop(s)
