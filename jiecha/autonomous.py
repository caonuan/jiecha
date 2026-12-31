"""把只读工具绑定到当前群，控制模型与数据库共用的检索时间。"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar

from . import activity, inbox, models, postgres, profiles, relay, research, sharing, storage
from .reasoning import InvalidSource

_deadline = ContextVar("jiecha_research_deadline", default=None)


@contextmanager
def budget(seconds):
    """嵌套的检索与最终回答共享一次试聊的截止时间。"""
    end = time.monotonic() + seconds
    outer = _deadline.get()
    if outer is not None:
        end = min(end, outer)
    token = _deadline.set(end)
    try:
        yield end
    finally:
        _deadline.reset(token)


def timeout():
    """限制单次模型请求的等待时间，给最终回答留出时间。"""
    end = _deadline.get()
    if end is None:
        return 120
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("本轮检索已超时")
    return remaining


def bind_models(search, check_binding):
    """只注入模型能力，供口吻预览与群问答共用。"""

    def consult(instruction, data, phase, *, tools=None, model_override=None):
        import json

        check_binding()
        rem = timeout()
        if rem < 2.0:
            raise TimeoutError("剩余时间不足")
        reserve = 3.5 if phase == "chat" else 4.5
        cap = 26 if phase == "chat" else (18 if phase == "decision" else 12)
        # 剩余时间不足 reserve 时不传负超时；保留至少 1.5 秒给当前判定，避免直接崩溃。
        alloc = min(rem - reserve, cap) if rem > reserve + 1.5 else max(1.5, min(rem - 0.3, cap))
        if isinstance(data, list):
            messages = [dict(role="system", content=instruction), *data]
        else:
            messages = [
                dict(role="system", content=instruction),
                dict(role="user", content=json.dumps(data, ensure_ascii=False)),
            ]
        temp = 0.72 if phase in ("chat", "decision") else 0.2
        max_tok = 2560 if phase == "chat" else (1024 if phase == "judge" else 920)
        use_native = bool(tools) and (
            models.complete is models._REAL_COMPLETE
            or getattr(models.complete, "_mock_wraps", None) is models._REAL_COMPLETE
        )
        with budget(alloc):
            try:
                if use_native:
                    result = models.complete_with_tools(
                        messages,
                        tools,
                        max_tokens=max_tok,
                        temperature=temp,
                        model_override=model_override,
                    )
                else:
                    result = models.complete(
                        messages,
                        max_tokens=max_tok,
                        temperature=temp,
                    )
            except models.RejectedResponse as exc:
                from .tracking import active

                exc.phase = phase
                if active.get():
                    active.get().step("reply_refused", dict(phase=phase))
                raise
        check_binding()
        return result

    consult._supports_tools = True
    search.consult = consult


def attach(
    search,
    home,
    group,
    check_binding,
    *,
    title=None,
    exclude_event=None,
    exclude_events=(),
    homepage_local=None,
    sender=None,
):
    """群 ID 和群名来自宿主绑定，模型不能指定档案、账号或群。"""
    excluded_ids = tuple(
        dict.fromkeys(
            e for e in ((exclude_event[1],) if exclude_event else ()) + tuple(exclude_events or ()) if e
        )
    )

    @contextmanager
    def archive():
        check_binding()
        with sharing.group_archive(home, group) as db:
            if (
                db is not None
                and title
                and not db.execute(
                    """
                SELECT 1 FROM groups WHERE account_id='main' AND group_id=?
                AND kind='group' AND group_name=?
            """,
                    (group, title),
                ).fetchone()
            ):
                raise InvalidSource("history_scope_mismatch")
            yield db
        check_binding()

    def secondary(db):
        # 群内发言必须核对发言人。只有本人在管理端试聊时才采用管理页映射。
        if exclude_event:
            local, _, nickname = exclude_event
            if local != group:
                if (
                    not isinstance(db, postgres.Archive)
                    or relay.resolve_reply_group(db, local, title, nickname, home=home) != group
                ):
                    raise InvalidSource("history_scope_mismatch")
                return local
        elif homepage_local:
            if relay.homepage_links(db).get(homepage_local) != group:
                raise InvalidSource("history_scope_mismatch")
            return homepage_local

    def non_evidence(db, ids):
        """按已取回的消息行号反查，覆盖本轮提问在生成期间才被归档的情况。"""
        local = exclude_event[0] if exclude_event else homepage_local
        if not ids or not local or not isinstance(db, postgres.Archive):
            return set()
        events = dict(
            db.execute(
                """
            SELECT event_id,message_row FROM desktop_events
            WHERE local_gid=? AND message_row=ANY(?::bigint[])
        """,
                (local, list(ids)),
            )
        )
        blocked = set()
        if excluded_ids:
            blocked.update(events[e] for e in excluded_ids if e in events)
        if events:
            blocked.update(events[e] for e in inbox.reply_events(home, local, events))
        return blocked

    from . import speaker

    def gender(person):
        check_binding()
        return profiles.gender(home, group, person)

    search.gender = gender
    if sender is not None and not exclude_event:
        raise InvalidSource("missing_sender_event")

    def directory():
        # 每轮只构造一次，避免常驻进程沿用编辑前的称呼。
        with archive() as db:
            if db is not None:
                secondary(db)
            return speaker.Directory(home, db, group)

    search.directory = directory
    search.sender = sender

    def stats(directory, targets, now, window):
        with archive() as db:
            if db is not None:
                secondary(db)
                return activity.compute(db, group, directory, targets, now, window)

    search.stats = stats

    search.check = check_binding

    bind_models(search, check_binding)
    if exclude_event or homepage_local:

        def media_source(**kwargs):
            from . import media_query

            return media_query.retrieve(
                home,
                archive,
                secondary,
                group,
                exclude_event[1] if exclude_event else None,
                consult=search.consult,
                **kwargs,
            )

        search.media_source = media_source

    def latest(*, now, window, limit):
        """按本群时间线倒取原文，和模型是否选择检索、向量索引进度无关。"""
        start, end = window or (0, int(now) + 1)
        with archive() as db:
            if db is None:
                return []
            other = secondary(db)
            groups = (group, other) if other else (group,)
            skip, args = "", ()
            if exclude_event and excluded_ids and isinstance(db, postgres.Archive):
                local = exclude_event[0]
                skip = """AND NOT EXISTS (SELECT 1 FROM desktop_events e WHERE e.local_gid=?
                    AND e.event_id=ANY(?::text[]) AND e.message_row=messages.id)"""
                args = local, list(excluded_ids)
            rows = db.execute(
                f"""
                SELECT id,timestamp,sender_id,sender_name,content,group_id,message_id,reply_to FROM messages
                WHERE account_id='main' AND group_id IN ({",".join("?" for _ in groups)})
                  AND timestamp>=? AND timestamp<?
                  AND type NOT IN (1,3) AND content<>'' {skip}
                ORDER BY timestamp DESC,position DESC,id DESC LIMIT ?
            """,
                (*groups, start, min(end, int(now) + 1), *args, limit),
            ).fetchall()
            # 只在已取回的同一原始群内解析原生引用。平台消息号不进入提示或跟踪。
            replies = non_evidence(db, [r["id"] for r in rows])
            ids = {}
            result = []
            for raw in reversed(rows):
                row = dict(raw)
                gid, mid, parent = row.pop("group_id"), row.pop("message_id"), row.pop("reply_to")
                row["assistant"] = row["id"] in replies
                if parent and (gid, parent) in ids:
                    row["reply_id"] = ids[gid, parent]
                if mid:
                    ids[gid, mid] = row["id"]
                result.append(row)
            return result

    def member(person_id):
        check_binding()
        profile = profiles.get(home, group, person_id, with_note=True, include_stats=False)
        # 发言计数走 stats。新消息不改变画像内容，也不该使在途回答失效。
        return {k: v for k, v in profile.items() if k not in {"messages", "texts", "first_at", "last_at"}}

    def version(person_id):
        check_binding()
        return profiles.version_stamp(home, group, person_id)

    def versions(person_ids):
        check_binding()
        return profiles.version_stamps(home, group, person_ids)

    def profiles_batch(person_ids):
        check_binding()
        stamps = profiles.version_stamps(home, group, person_ids)
        docs = profiles.get_many(home, group, person_ids, with_note=True, include_stats=False)
        rows = {}
        for pid, doc in docs.items():
            clean_doc = {k: v for k, v in doc.items() if k not in {"messages", "texts", "first_at", "last_at"}}
            row = research.format_profile_row(group, pid, clean_doc)
            if row:
                rows[pid] = row
        return rows, stamps

    def step(*, command, question, now, window, visible, targets, hint, dated=()):
        since, until = window or (None, None)
        with archive() as db:
            if db is None:
                return [], {"status": "no_archive"}
            storage.map_local(db)
            end = time.monotonic() + timeout()
            if isinstance(db, postgres.Archive):
                db.deadline = end
            else:
                db.set_progress_handler(lambda: int(time.monotonic() >= end), 10000)
            return research.step(
                db,
                group_id=group,
                secondary=secondary(db),
                question=question,
                command=command,
                visible=visible,
                dated=dated,
                now=now,
                embed=models.embed,
                profile_lookup=member,
                since=since,
                until=until,
                targets=targets,
                hint=hint,
                non_evidence=lambda ids: (
                    non_evidence(db, ids) | getattr(search, "exclude", lambda ids: set())(ids)
                ),
            )

    search.latest = latest
    search.step = step
    search.profile_version = version
    search.profile_versions = versions
    search.profiles_batch = profiles_batch
    search._default_step = step
    search._default_profile_version = version

    def load_avatars():
        from . import avatars as av
        check_binding()
        local = exclude_event[0] if exclude_event else homepage_local
        return av.load_for_group(home, local)

    search.avatars = load_avatars

    def load_stickers(since):
        from . import stickers as st
        check_binding()
        local = exclude_event[0] if exclude_event else homepage_local
        return st.load_recent_for_group(home, local, since=since)

    search.stickers = load_stickers

    def load_knowledge(now):
        from . import group_knowledge
        check_binding()
        return group_knowledge.load_for_group(home, group, now=now)

    def query_events(q, *, as_of=None):
        from . import group_knowledge
        check_binding()
        return group_knowledge.search_events(home, group, q, as_of=as_of)

    search.knowledge = load_knowledge
    search.search_events = query_events

    _RECALL_STOP = frozenset({
        "什么", "怎么", "哪个", "哪些", "哪位", "哪里", "群里", "群友", "一下", "刚才",
        "今天", "昨天", "明天", "大家", "你们", "我们", "他们", "自己", "是不是", "有没有",
        "可以", "这个", "那个", "这样", "那样", "意思", "时候", "现在", "最近", "怎么回事",
    })

    def subconscious_recall(query, now, exclude_ids):
        import json as _json
        from . import qdrant as qd, search as search_mod
        check_binding()
        q = (query or "").strip()[:160]
        if len(q) < 4:
            return []
        real_complete = (
            models.complete is models._REAL_COMPLETE
            or getattr(models.complete, "_mock_wraps", None) is models._REAL_COMPLETE
        )
        use_embed = (
            models.embed
            if (real_complete
                and models._http is models._REAL_HTTP
                and models._exchange is models._REAL_EXCHANGE)
            else None
        )
        with archive() as db:
            if db is None:
                return []
            secondary(db)
            alloc = min(0.45, max(0.15, timeout() - 3.0))
            end = time.monotonic() + alloc
            if isinstance(db, postgres.Archive):
                db.deadline = end
            else:
                db.set_progress_handler(lambda: int(time.monotonic() >= end), 10000)
            toks = [t for t in search_mod.tokens(q) if len(t) >= 2 and t not in _RECALL_STOP]
            st = qd.state(db) if (use_embed and isinstance(db, postgres.Archive)) else None
            # 向量库优先，限制查询耗时以免阻塞实时回复
            if st and st["enabled"] and st["ready"] and st["points"]:
                try:
                    with budget(alloc):
                        blob = search_mod._vectors(use_embed, [q], qd.DIM)[0]
                        scores = qd.query(st, blob, group, None, None, int(now) + 1, 6)
                except Exception:
                    return []
                if not scores:
                    return []
                cids = [cid for cid, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)]
                try:
                    rows = db.execute(
                        """SELECT c.id, c.content, c.message_ids,
                                  (SELECT timestamp FROM messages WHERE id=c.last_id) AS ts
                           FROM chunks c JOIN groups g USING(account_id,group_id)
                           WHERE c.account_id='main' AND c.group_id=? AND g.kind='group'
                             AND c.id=ANY(?::bigint[])""",
                        (group, cids),
                    ).fetchall()
                except Exception:
                    return []
                by_id = {row["id"]: row for row in rows}
                all_mids = []
                parsed_mids = {}
                for cid in cids:
                    row = by_id.get(cid)
                    if not row:
                        continue
                    try:
                        mids = [int(x) for x in _json.loads(row["message_ids"] or "[]")]
                    except (ValueError, TypeError):
                        mids = []
                    parsed_mids[cid] = mids
                    all_mids.extend(mids)
                blocked = non_evidence(db, all_mids) if all_mids else set()
                out = []
                for cid in cids:
                    row = by_id.get(cid)
                    if not row or row["ts"] is None or row["ts"] > now:
                        continue
                    mids = parsed_mids.get(cid) or []
                    if any(mid in exclude_ids or mid in blocked for mid in mids):
                        continue
                    sim = scores[cid]
                    body = (row["content"] or "").strip()
                    lex_hit = any(t.casefold() in body.casefold() for t in toks)
                    if sim < 0.52 and not (lex_hit and sim >= 0.44):
                        continue
                    out.append(dict(
                        id=cid,
                        group_id=group,
                        timestamp=row["ts"],
                        sender_name="",
                        content=body[:180],
                        similarity=sim,
                    ))
                    if len(out) >= 3:
                        break
                return out

            # SQLite / 无 Qdrant 沙盒回退到轻量词法检索（<3ms）
            try:
                hits = search_mod.search(
                    db, q, account_id="main", group_id=group,
                    limit=4, embed=None, now=now,
                )
            except Exception:
                return []
            blocked = non_evidence(db, [h["id"] for h in hits if h.get("id")])
            out = []
            for h in hits:
                mid = h.get("id")
                if mid in exclude_ids or mid in blocked:
                    continue
                body = (h.get("content") or "").strip()
                if not any(t.casefold() in body.casefold() for t in toks):
                    continue
                out.append(dict(
                    id=mid,
                    group_id=h.get("group_id", group),
                    timestamp=h["timestamp"],
                    sender_name=h.get("sender_name") or "群友",
                    content=body[:180],
                    similarity=None,
                ))
                if len(out) >= 3:
                    break
            return out

    # 试聊（无 exclude_event）与实时副号发送前草稿（有 request）均不提前污染线上社交状态：
    # 实时副号在 live.py 确认 delivery == 'sent' 后再单事务原子提交；离线沙盒评测保留即时写入。
    defer_social = (exclude_event is None) or (getattr(search, "request", None) is not None)

    def social_hint(speaker_key, question, now, *, scene="casual", turns=None, exclude_names=(), quoted_bot=False):
        from . import social
        check_binding()
        return social.observe_and_hint(
            home, group, speaker_key, question, now,
            scene=scene, turns=turns, commit=not defer_social,
            exclude_names=exclude_names, quoted_bot=quoted_bot,
        )

    def social_record(reply_text, now):
        from . import social
        check_binding()
        social.record_reply(home, group, reply_text, now)

    search.subconscious_recall = subconscious_recall
    search.social_hint = social_hint
    search.social_record = None if defer_social else social_record
