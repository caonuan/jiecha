"""精简、静态化的提示词构建：保证 KV-Cache 前缀复用、高拟人度与自然对话体验。"""

from datetime import datetime
import json
import re

from .. import reasoning as r, safety, voice

_WEEKDAY = "一二三四五六日"
_QUOTE_TAG = re.compile(r"(?:（引用([^（）]{1,48})）|（附引用，已省略引文）)$")


def rendered_persona(s):
    cached = getattr(s, "_rendered_persona", None)
    if cached is None:
        cached = voice.render(s.turn.persona)
        s._rendered_persona = cached
    return cached


def system_prompt(s, *, native_tools=False):
    """System prompt 保持按群静态不变，最大化 llama.cpp 前缀 KV-Cache 复用。"""
    t, c, api = s.turn, s.scope, s.services
    persona = rendered_persona(s)
    name = persona.get("name", voice.ASSISTANT_NAME)
    base = (
        f"你叫{name}，就在这个微信群里跟着大家日常聊天。\n"
        f"{persona.get('style', '')}{persona.get('cadence', '')}最多 {t.limit} 字。"
    )
    if not t.reply:
        base += "\n当前任务：替本人代拟一条直接可发到群里的消息。"

    has_archive = bool(c.directory and api.step)
    has_media = bool(c.directory and api.media_source)
    has_web = bool(api.web_search)

    if not (has_archive or has_media or has_web):
        return (
            base
            + "\n直接输出给群友看的纯文本回复，不要用 Markdown、不要写思考过程、不要输出 JSON。"
            + "\n分清人物指代与立场，别把某人评价别人的话安到他自己头上，也别把引用你旧答的其他人错认成原提问人；微信头像只以本轮【已看到的微信头像】或【图片/视频画面】为准，里面没有的头像就是看不到，直接说看不到、让对方发图，别瞎编。"
            + "\n遵守微信平台安全规范与国家法律法规，不生成违法违规、涉政敏感、暴恐违禁或色情低俗内容。"
        )

    if native_tools:
        tool_rule = (
            "5. 【近期群聊】已有足够信息时直接用纯文本自然回复，绝不输出 JSON；只有确实缺少更早群记录、群统计、画面或公网实时信息时才调用工具"
            "（需要多个信息源可同轮并行调用；同一时段查无记录就如实说没翻到，不要反复换工具重复查）。"
        )
    else:
        tool_lines = []
        if has_archive:
            tool_lines.extend([
                '- {"action":"search","query":"核心关键词"} 查本群更早聊天记录（可选 person/start/end/limit）',
                '- {"action":"read","mode":"latest"} 按时间翻阅本群原话（可选 query/person/start/end/limit/cursor）',
                '- {"action":"context","ref":"e1","before":5,"after":5} 展开某条记录的前后对话',
                '- {"action":"period"} 汇总指定多日（2-31天）群聊话题',
                '- {"action":"stats"} 查群成员发言量、排名与表情占比（可选 person）',
                '- {"action":"search_events","query":"关键词"} 查本群历史事件与计划变更链（可选 as_of="YYYY-MM-DD" 回溯当时有效方案）',
                '- {"action":"profile","person":"p1"} 查本群某成员的画像摘要',
                '- {"action":"date","ref":"e1","term":"明天"} 或 {"action":"calculate","items":["v1","v2"],"people":"question"} 精确算日期或金额',
            ])
        if has_media:
            tool_lines.append('- {"action":"media"} 查看群里近期图片或视频的画面识别结果')
        if has_web:
            tool_lines.append('- {"action":"web_search","query":"简洁的公开搜索词","news":false} 搜索公网实时信息、新闻、商家或百科（查近期新闻设 news 为 true）')
        tool_rule = (
            "5. 只有真的缺少更早群记录、具体原话、群统计、画面内容或公网最新信息时，才只输出单个 JSON 对象调用工具（前面和后面都不要写任何过渡语或解释）：\n"
            + "\n".join(tool_lines)
        )

    few_shot = (
        "\n\n遇到玩笑可以顺着接话。只参考当前话题，不编造人物经历，也不拿私事打趣。"
        "查具体事实时，明确区分原话、推测和没有材料支持的结论。"
        "换人引用时，注意当前提问者和原发言者可能是不同的人。"
    )

    return (
        base
        + "\n\n聊天与工具规则：\n"
        "1. 直接输出发到微信群的纯文本（绝不包 JSON、不用 Markdown、不带内部编号 e1/p1）。严禁空行；普通短回复连成一段，盘点多件事或展开完整画像/名册时用单换行分段。\n"
        "2. 只回答当前问题。成员信息仅使用本群获准共享且与问题相关的部分，不复述私下备注、联系方式、精确住址、私人资产或整份成员资料。\n"
        "3. 分清人物指代与立场：在「A: @B ...」「A（回复B）: ...」「A（引用B）: ...」里，A 是在说 B（或说你），绝不把 A 评价别人的话反手安到 A 自己头上；当提问人 C 问起另一位群友 B 的事时，回复里的「你」只能指正在说话的 C，提到 B 必须称呼 B 或「他/她」，绝不能把 B 的事安到「你」头上；如果群友 B 引用了你之前回给 A 的旧答，旧答里的「你」指的仍是 A，现在说话的是 B，要站在 B 的立场接话，绝不把 B 当成 A。\n"
        "4. 诚实面对视觉与记忆边界：微信头像只以本轮【已看到的微信头像】或【图片/视频画面】为准；里面列出的头像可以直接自然聊、吐槽或回答细节，里面没列出的头像就是看不到，直接自然说还没看过、让对方发图，绝不瞎编。问到具体日期、地点、数字、原话或群历史事实时实事求是，没翻到就直说没看到；区分「群里发过通知」与「某成员本人看过或表态确认过」，对方未回复时不臆断他已知情；同一简称被群友用来指代不同事物时分别说明或先确认；引用公网结果顺口带句来源就行。\n"
        + tool_rule
        + "\n6. 不替群友承诺请客/转账/赴约，不假装执行过发私聊或系统命令；遵守微信安全规范与国家法律法规，不输出违法、涉政敏感、暴恐违禁或色情内容。"
        + few_shot
    )


def _fmt_recent_time(ts, now, *, dated=False):
    dt = datetime.fromtimestamp(ts, r._CST)
    cur = datetime.fromtimestamp(now, r._CST)
    if dated:
        days = (cur.date() - dt.date()).days
        label = {0: "今天", 1: "昨天", 2: "前天"}.get(days, "")
        return label + dt.strftime("%m-%d %H:%M" if dt.year == cur.year else "%Y-%m-%d %H:%M")
    if dt.date() == cur.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _resolve_label(directory, raw):
    raw = (raw or "").strip()
    if not raw:
        return "", None
    if directory:
        p = directory.lookup(raw)
        if p.person is not None:
            return p.preferred or p.display or raw, p.person
        if p.display:
            return p.display, None
    return raw, None


def _prefix_sections(s):
    """构建按群稳定/半静态的前缀块（群像速写、黑话、近期有效动态与近期群聊），最大化 KV-Cache 前缀命中。"""
    t, c = s.turn, s.scope
    sections = []

    if s.preloaded_roster:
        rlines = [
            f"- {item['name']}：{item['tagline']}" + (f"（{item['relations']}）" if item.get("relations") else "")
            for item in s.preloaded_roster
        ]
        sections.append("【本群活人速写（群内接梗印象，非隐私事实）】\n" + "\n".join(rlines))

    if s.preloaded_jargon:
        jlines = [f"- {item['term']}：{item['meaning']}" for item in s.preloaded_jargon]
        sections.append("【本群黑话/常用梗】\n" + "\n".join(jlines))

    if s.preloaded_events:
        elines = []
        for ev in s.preloaded_events:
            tag = f"（{ev['event_date']}）" if ev.get("event_date") else ""
            elines.append(f"- {ev['topic']}{tag}：{ev['summary']}")
        sections.append("【本群近期有效动态（已自动覆盖过期旧方案）】\n" + "\n".join(elines))

    d = c.directory
    bot_name = (rendered_persona(s).get("name") or voice.ASSISTANT_NAME).strip()
    bot_names = {voice.ASSISTANT_NAME.casefold(), bot_name.casefold()}

    event_window = bool(c.window and not c.message_window)
    if s.recent_messages:
        lines = []
        quotes = {}
        for row in s.recent_messages:
            if row.get("assistant"):
                sender = f"{bot_name}(我)"
            else:
                sender = row.get("sender_name") or "群友"
                if d and (p := d.lookup(sender)).person and p.preferred:
                    sender = p.preferred
            stamp = _fmt_recent_time(row["timestamp"], t.now, dated=event_window)
            content = row["content"]
            # 二次按最终可见行关联，过滤、截断或超窗的原文不会被引用带回来。
            parent = quotes.get(row.get("reply_id"))
            quote_match = _QUOTE_TAG.search(content)
            if parent:
                link = f"（回复{parent}）"
                if quote_match:
                    content = content[:quote_match.start()].rstrip() or "（引用消息）"
            elif quote_match:
                target = (quote_match[1] or "").strip()
                content = content[:quote_match.start()].rstrip() or "（引用消息）"
                if target:
                    if target.casefold() in bot_names:
                        target = "我"
                    elif d and (p := d.lookup(target)).person and p.preferred:
                        target = p.preferred
                    link = f"（引用{target}）"
                else:
                    link = "（附引用）"
            else:
                link = ""
            lines.append(f"{stamp} {sender}{link}: {content}")
            if row.get("id") is not None:
                excerpt = content if len(content) <= 36 else content[:35] + "…"
                quotes[row["id"]] = f"{sender}「{excerpt}」"
        # 标题提示保持静态不变（不再随 30 分钟内是否有机器人发言来回翻转），稳住 KV-Cache 前缀
        heading = "【近期群聊】"
        if event_window:
            heading += "行首是发言时间。按原话判断事情发生在哪天，留意提前约定、事后复述和本人更正。"
        heading += "标(我)的是你刚才的回复，仅作对话衔接，不算群友事实依据。"
        sections.append(heading + "\n" + "\n".join(lines))
    return sections


def _dynamic_sections(s, allowed):
    """构建单轮动态段（头像、脑海闪回、提及画像、媒体、引用、气氛、时间与当前消息）。"""
    t, c, api = s.turn, s.scope, s.services
    d = c.directory
    dt = datetime.fromtimestamp(t.now, r._CST)
    footer_meta = f"当前时间：{dt.strftime('%Y-%m-%d %H:%M')} 周{_WEEKDAY[dt.weekday()]}"
    who = ""
    if c.speaker:
        who = c.speaker.preferred or c.speaker.display or "群友"
        footer_meta += f" | 当前提问人：{who}（回复里的「你」只指{who}）"
    event_window = bool(c.window and not c.message_window)
    sections = []

    if s.preloaded_avatars:
        alines = [f"- {label}：{desc}" for label, desc in s.preloaded_avatars]
        sections.append("【已看到的微信头像（未列出的成员暂未看过）】\n" + "\n".join(alines))

    if s.preloaded_recall:
        flines = []
        for row in s.preloaded_recall:
            sn = (row.get("sender_name") or "").strip()
            if sn and d and (p := d.lookup(sn)).person and p.preferred:
                sn = p.preferred
            st = _fmt_recent_time(row["timestamp"], t.now, dated=True)
            prefix = f"{st} {sn}: " if sn else f"{st} "
            flines.append(f"- {prefix}{row['content']}")
        sections.append(
            "【脑海闪回（本群更早聊过的相关旧话；若正好是当前梗或问题的出处，直接结合它回答）】\n"
            + "\n".join(flines)
        )

    if s.preloaded_profiles:
        plines = [f"- {name}：\n{summary}" for name, summary in s.preloaded_profiles.items()]
        heading = (
            "【本轮会话相关成员资料（长期背景画像，仅供参考，不代表指定时间范围内的新发言或近况；查某天谁说过什么仍以群聊记录为准）】"
            if c.window
            else "【本轮会话相关成员资料（完整档案；仅在话题涉及对应成员时自然参考，群友问画像或要求完整输出时优先据此展开，不要只看一句话速写）】"
        )
        sections.append(heading + "\n" + "\n".join(plines))

    if s.preloaded_member_dir:
        sections.append(
            f"【本群成员名册（共 {len(s.preloaded_member_dir)} 人；仅本群公开网名/群昵称/外号与已核验性别；"
            "标「未确认」的绝不瞎猜，不要透露或编造真实姓名；人数多时精简排版以控制在字数上限内）】\n"
            + "\n".join(f"- {line}" for line in s.preloaded_member_dir)
        )

    if c.members and ({"search", "read", "profile", "stats"} & allowed):
        mlines = [
            f"{k}={v.preferred or v.display}" + (f"({v.name})" if v.name and v.name != (v.preferred or v.display) else "")
            for k, v in c.members.items()
        ]
        sections.append("【成员参数】" + "，".join(mlines))

    if c.window:
        label = "查档工具默认发言范围" if event_window else "时间范围"
        sections.append(f"【{label}】{r._fmt(c.window[0])} 至 {r._fmt(min(c.window[1] - 1, t.now))}")

    if s.media:
        from .tools import format_media
        sections.append("【图片/视频画面】\n" + format_media(s.media))

    if t.cited:
        try:
            cited = json.loads(t.cited)
            cited_author = cited.get("作者", "")
            if cited_author:
                resolved, _ = _resolve_label(d, cited_author)
                cited_author = resolved or cited_author
            sections.append(f"【引用群友消息】{cited_author}：{cited.get('原文', '')}")
        except (ValueError, TypeError):
            sections.append(f"【引用群友消息】{t.cited}")
    elif t.quote:
        orig_who, orig_pid = _resolve_label(d, c.quoted_sender)
        who_pid = c.speaker.person if c.speaker else None
        same_person = bool(
            orig_who and (
                (orig_pid is not None and who_pid is not None and orig_pid == who_pid)
                or (orig_pid is None and who_pid is None and who and orig_who == who)
            )
        )
        if orig_who and who and not same_person:
            sections.append(
                f"【引用助手旧答（这是你之前回给「{orig_who}」的话，旧答里的「你」指{orig_who}；"
                f"现在引用的是「{who}」，站在{who}的立场接话，别把{who}当成{orig_who}）】{t.quote}"
            )
            if c.quoted_question:
                sections.append(f"【旧答对应原问（{orig_who} 问的）】{c.quoted_question}")
        elif orig_who:
            sections.append(f"【引用助手旧答（之前回给「{orig_who}」）】{t.quote}")
            if c.quoted_question:
                sections.append(f"【旧答对应原问（{orig_who} 问的）】{c.quoted_question}")
        else:
            sections.append(f"【引用助手旧答】{t.quote}")
            if c.quoted_question:
                sections.append(f"【旧答对应原问】{c.quoted_question}")

    if api.request and api.request.parts and len(api.request.parts) > 1:
        sections.append("【提问人连续补充】" + "；".join(api.request.parts[1:]))

    avoid = (s.social_hints or {}).get("anti_repeat") or []
    if avoid:
        sections.append("【防复读提醒】你刚说过这些词/角度（" + "、".join(avoid) + "），这轮换个新角度和说法，别再重复。")
    attitude = (s.social_hints or {}).get("attitude") or ""
    if attitude:
        sections.append(f"【当前态度】{attitude}")
    from .. import social as _social
    directive = _social.scene_directive(s.scene)
    if directive:
        sections.append(directive)

    sections.append(footer_meta)
    who_tag = (c.speaker.preferred or c.speaker.display) if c.speaker else ""
    sections.append(f"【当前消息（{who_tag}）】{t.question}" if who_tag else f"【当前消息】{t.question}")
    return sections


def prefix_prompt(s):
    sections = _prefix_sections(s)
    return safety.redact("\n\n".join(sections)) if sections else ""


def dynamic_prompt(s, allowed):
    return safety.redact("\n\n".join(_dynamic_sections(s, allowed)))


def user_prompt(s, allowed):
    """按变更频率从低到高组织上下文：稳定群知识/近聊前缀在前、动态闪回/气氛/时间/当前消息在后，最大化 KV-Cache 命中。"""
    t, c = s.turn, s.scope
    if (not c.directory and not s.recent_messages and not s.media
            and not s.preloaded_avatars and not s.preloaded_jargon
            and not s.preloaded_events and not s.preloaded_roster
            and not s.preloaded_member_dir
            and not s.preloaded_recall and not t.cited and not t.quote):
        return safety.redact(t.question)
    sections = _prefix_sections(s) + _dynamic_sections(s, allowed)
    return safety.redact("\n\n".join(sections))


def bound_material(s, room, search, profiles):
    """兼容无 consult 回调的离线单测路径。"""
    t, c = s.turn, s.scope
    if not search and not s.services.latest:
        return
    casual = bool(r._CASUAL.fullmatch(t.question))
    rows = (
        []
        if casual
        else [x for x in r._recent(s.recent(), t.now, c.window, s.services.latest) if not x.get("assistant")]
    )
    follow = bool(t.history or r._FOLLOW.search(t.question))
    recent = [x["content"] for x in rows if t.now - x["timestamp"] < 1800]
    if (
        follow
        and r._AMBIGUOUS.fullmatch(t.question)
        and not t.history
        and not recent
        and not (rows and s.services.latest)
    ):
        return r._clarify(t.limit, False)
    pieces = [m["content"] for m in t.history[-4:]] if t.history else recent[-2:]
    q = " ".join([*pieces, t.question]) if follow else t.question
    start, end = c.window or (None, None)
    s.trace(
        "plan",
        intent="follow_up" if follow else "request",
        query=q,
        since=start,
        until=end,
        turn_count=len(t.history),
    )
    s.trace("recent", rows=rows, count=len(rows))
    s.recent_count = len(rows)
    s.data["近期群消息"] = [r.prompt_message(row, t.now) for row in rows]
    s.data["此前问答"] = t.history
    if not search or casual or not (t.reply or r._RECALL.search(q)):
        return
    hits = r._lookup(search, c.group, room, q, c.window)
    s.trace("search", rows=hits, count=len(hits))
    s.rows = {f"e{i}": row for i, row in enumerate(hits, 1)}
    s.data["本群历史"] = [r.prompt_message(row, t.now) for row in hits]
    if not c.window and hits and all((x.get("timestamp") or t.now) < t.now - 30 * 86400 for x in hits):
        s.data["时效提醒"] = "仅有旧记录，请注明日期，不代表现状"
    if profiles and not c.window:
        background = r._background(profiles, c.group, q)
        s.trace("profiles", rows=background)
        s.data["本群成员背景"] = background
        if r._ASK_HOME.match(q) and not r._home_evidence(background, hits):
            return "这点确认不了。"
    if not hits and not rows and not t.history and r._RECALL.search(q):
        return r._clarify(t.limit, False)
