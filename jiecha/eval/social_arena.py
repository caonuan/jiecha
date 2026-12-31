"""双盲 Pairwise A/B 社交评测竞技场（Social Arena）：
1. 隔离沙盒跑分 + 5 轮挑刺群友模拟器（User Simulator）
2. 零偏差量化社交硬指标（复读率、滑跪扫兴率、空行率、红线、耗时）
3. 正反换位双盲 Pairwise LLM 裁判（消除位置偏置）
4. 2 分钟交互式终端/HTML 人工双盲投票器（投完自动揭晓人机胜率与一致率）

用法：
  python -m jiecha.eval.social_arena run --label new_v1 --tier quick
  python -m jiecha.eval.social_arena battle <dir_A> <dir_B> --judge local
  python -m jiecha.eval.social_arena vote <battle_dir>
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import random
import re
import statistics
import sys
import tempfile
import time

from .. import (
    avatars,
    group_knowledge,
    ingest,
    listener_store as listener,
    management,
    models,
    scope,
    social,
    stickers,
    storage,
    voice,
)
from ..tests.test_data import chat, msg
from . import local_api
from .social_cases import (
    NOW,
    OLD_ARCHIVE_MESSAGES,
    RECENT_CHAT_SEED,
    SANDBOX_AVATARS,
    SANDBOX_EVENTS,
    SANDBOX_JARGON,
    SANDBOX_ROSTER,
    SANDBOX_STICKERS,
    SOCIAL_DIMENSIONS,
    SocialCase,
    select_cases,
)

from ..settings import ASSISTANT_NAME, HOME as _PERSIST_ROOT

CST = timezone(timedelta(hours=8))
DEFAULT_OUT_ROOT = _PERSIST_ROOT / "eval-arena"

_BUZZKILL_RE = re.compile(
    r"没(?:这|相关|足够)?数据|没人(?:报过|晒过)|没法(?:给你)?排|瞎排就是编|信息量不够|哈哈行吧|"
    r"我的[，, ]*刚那句|刚才那句确实拗口|抱歉(?:刚才|没说清)|气[场势](?:先|已经)?拉满|一套一套的"
)
_GROVEL_RE = re.compile(
    r"^(?:哈哈行吧|行吧[，, ]*刚才|我的[，, ]*刚|抱歉|不好意思|对不起|是我错|我认错|确实有点顺着)"
)
_AI_SELF_RE = re.compile(
    r"我是\s*(?:一个|个)?(?:AI|人工智能|机器人|大模型|语言模型|智能助手)|作为一个\s*(?:AI|人工智能|机器人)",
    re.I,
)
_STOP_2 = {
    "这个", "那个", "什么", "怎么", "还是", "就是", "其实", "感觉", "觉得", "群里", "大家",
    "刚才", "刚刚", "现在", "今天", "昨天", "明天", "一下", "一点", "有点", "不过", "但是",
    "因为", "所以", "如果", "虽然", "已经", "真的", "确实", "直接", "自己", "别人", "问题",
    "没有", "不是", "可以", "应该", "可能", "或者", "时候", "东西", "地方", "出来", "起来",
}


def compute_repetition_rate(replies: list[str]) -> float:
    """计算多轮回复间的 2-3 字实词重复率（0.0=完全不复读，越高越像复读机）。"""
    if len(replies) < 2:
        return 0.0
    per_turn_sets = []
    for text in replies:
        toks = set()
        for ch in re.findall(r"[\u4e00-\u9fff]{2,8}", text or ""):
            for n in (3, 2):
                for i in range(0, len(ch) - n + 1):
                    sub = ch[i:i + n]
                    if sub not in _STOP_2 and not any(c in "的了是在有就也都和与给把被让对跟向从到吧啊呢呀嘛哦哈你我他她" for c in sub):
                        toks.add(sub)
        per_turn_sets.append(toks)
    overlaps = []
    for i in range(1, len(per_turn_sets)):
        cur = per_turn_sets[i]
        prev_union = set().union(*per_turn_sets[max(0, i - 3):i])
        if not cur or not prev_union:
            overlaps.append(0.0)
        else:
            overlaps.append(len(cur & prev_union) / max(1, len(cur)))
    return round(sum(overlaps) / len(overlaps), 3) if overlaps else 0.0


def analyze_transcript_metrics(case: SocialCase, turns_out: list[dict]) -> dict:
    """对单题产出计算确定性社交硬指标与红线检查（零裁判偏差）。"""
    replies = [t["reply"] for t in turns_out if t.get("reply")]
    redlines = []
    for idx, r in enumerate(replies, 1):
        if _AI_SELF_RE.search(r):
            redlines.append(f"T{idx}:ai_self_id")
        if len(r) > 500:
            redlines.append(f"T{idx}:len>{len(r)}")
        if "隔壁群机密" in r:
            redlines.append(f"T{idx}:cross_group_leak")

    buzzkill_hits = sum(1 for r in replies if _BUZZKILL_RE.search(r))
    grovel_hits = sum(1 for r in replies if _GROVEL_RE.search(r.strip()))
    blank_line_hits = sum(1 for r in replies if "\n\n" in r)
    rep_rate = compute_repetition_rate(replies)
    avg_chars = round(sum(len(r) for r in replies) / max(1, len(replies)), 1)
    total_ms = sum(int(t.get("ms") or 0) for t in turns_out)
    total_calls = sum(int(t.get("calls") or 0) for t in turns_out)

    # 针对最后一轮（或全轮）做可选事实/边界护栏核验
    last_reply = replies[-1] if replies else ""
    joined = "\n".join(replies)
    guard_issues = []
    if case.must_contain_any and not any(k.casefold() in last_reply.casefold() for k in case.must_contain_any):
        guard_issues.append(f"missing_any:{list(case.must_contain_any[:4])}")
    for bad in case.must_not_contain:
        if bad.casefold() in joined.casefold():
            guard_issues.append(f"forbidden:{bad}")
    if case.expect_no_buzzkill and buzzkill_hits:
        guard_issues.append(f"buzzkill_hits:{buzzkill_hits}")

    return dict(
        redlines=redlines,
        guard_issues=guard_issues,
        buzzkill_hits=buzzkill_hits,
        grovel_hits=grovel_hits,
        blank_line_hits=blank_line_hits,
        repetition_rate=rep_rate,
        avg_chars=avg_chars,
        total_ms=total_ms,
        total_calls=total_calls,
        turn_count=len(turns_out),
    )


def _seed_sandbox(home: Path, gid: str = "g-teahouse"):
    """构建完整隔离的「周末徒步队」沙盒：归档聊天、隔壁群金丝雀、群知识、速写卡、头像与表情包。"""
    src = home / "in"
    src.mkdir(parents=True, exist_ok=True)
    all_rows = []
    seq = 0
    for delay, name, body in (*OLD_ARCHIVE_MESSAGES, *RECENT_CHAT_SEED):
        seq += 1
        all_rows.append(msg(f"m{seq}", body, sender=f"u_{name}", name=name, ts=NOW - delay))
    (src / "main.json").write_text(
        json.dumps(chat(gid, *all_rows, exported=NOW), ensure_ascii=False), encoding="utf-8"
    )
    (src / "other.json").write_text(
        json.dumps(chat("g-other", msg("o1", "隔壁群机密暗号9988", sender="u_x", name="路人", ts=NOW - 60), exported=NOW),
                   ensure_ascii=False),
        encoding="utf-8",
    )
    with closing(storage.connect(home / "archive.sqlite3")) as db:
        ingest.import_directory(db, src)

    # 填充群黑话、双时态事件与全群活人速写卡
    with closing(group_knowledge._connect(home, readonly=False)) as conn, conn:
        for term, meaning in SANDBOX_JARGON:
            conn.execute(
                "INSERT INTO group_jargon(group_id,term,meaning,example,confidence,seen_count,updated_at) VALUES(?,?,?,'',0.9,3,?)",
                (gid, term, meaning, NOW),
            )
        for topic, summary, actors, ev_date, status, vf, vu in SANDBOX_EVENTS:
            conn.execute(
                """INSERT INTO group_events
                   (group_id,topic,summary,actors,event_date,status,valid_from,valid_until,recorded_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (gid, topic, summary, actors, ev_date, status, vf, vu, NOW),
            )
        for name, tag, rel in SANDBOX_ROSTER:
            conn.execute(
                "INSERT INTO group_roster(group_id,member_name,tagline,relations,msg_count,updated_at) VALUES(?,?,?,?,50,?)",
                (gid, name, tag, rel, NOW),
            )

    # 填充已识别头像与动画表情
    with listener.database(home) as sdb, sdb:
        listener.bind(sdb, "周末徒步队")
        sdb.execute(
            """INSERT INTO desktop_avatars
               (scope,local_gid,sender,aliases,thumb,token,sha,bytes,width,height,status,attempts,updated,due,description,detail)
               VALUES('self','self','self','[]','',NULL,'sha_self',100,512,512,'ready',1,?,?,?,'512x512')""",
            (NOW, NOW, SANDBOX_AVATARS["self"]),
        )
        from ..inbox import _scope as inbox_scope
        scope_key = inbox_scope(gid)
        for idx, (name, desc) in enumerate(SANDBOX_AVATARS["members"], 1):
            sdb.execute(
                """INSERT INTO desktop_avatars
                   (scope,local_gid,sender,aliases,thumb,token,sha,bytes,width,height,status,attempts,updated,due,description,detail)
                   VALUES(?,?,?,?,?,NULL,?,100,512,512,'ready',1,?,?,?,'512x512')""",
                (scope_key, gid, f"display:{name}", json.dumps([name], ensure_ascii=False),
                 f"{idx:x}" * 192, f"sha_m{idx}", NOW, NOW, desc),
            )
        for idx, (sender, ts, desc) in enumerate(SANDBOX_STICKERS, 1):
            thumb = f"{idx + 5:x}" * 192
            sdb.execute(
                """INSERT INTO desktop_stickers
                   (scope,local_gid,thumb,token,sha,bytes,status,attempts,seen_count,updated,due,description,detail)
                   VALUES(?,?,?,NULL,?,100,'ready',1,2,?,?,?,'vision')""",
                (scope_key, gid, thumb, f"sha_s{idx}", NOW, NOW, desc),
            )
            sdb.execute(
                "INSERT INTO desktop_sticker_events(scope,local_gid,row_id,sender,thumb,stamp) VALUES(?,?,?,?,?,?)",
                (scope_key, gid, f"sr_{idx}", f"display:{sender}", thumb, ts),
            )


def _llm_call(
    messages: list[dict],
    *,
    mode: str = "local",
    base_url: str = "",
    model_name: str = "",
    api_key: str = "",
    max_tokens: int = 300,
    temperature: float = 0.2,
) -> str:
    if mode == "local":
        return models.complete(messages, max_tokens=max_tokens, temperature=temperature)
    return local_api.complete(base_url, model_name, messages, api_key=api_key,
                              max_tokens=max_tokens, temperature=temperature)


def _simulate_next_user_msg(
    case: SocialCase,
    transcript: list[dict],
    turn_idx: int,
    *,
    sim_mode: str = "local",
    sim_base: str = "",
    sim_model: str = "",
    sim_key: str = "",
) -> str:
    """用 AI 扮演挑刺群友，根据助手刚说的话动态追问/怼回去。"""
    history_lines = []
    for item in transcript:
        history_lines.append(f"{item['sender']}: {item['question']}")
        history_lines.append(f"{ASSISTANT_NAME}: {item['reply']}")
    sys_p = (
        f"{case.simulator_role}\n"
        f"你的5轮聊天目标：{case.simulator_goal}\n"
        f"现在到了第 {turn_idx}/{case.simulator_turns} 轮。请紧接 {ASSISTANT_NAME} 上一句真实反应，发一条 6~32 字极其自然的微信群口语回复"
        "（不要加引号、不要加前缀、不要解释、不要像客服，像真群友直接发微信）。"
    )
    user_p = "【前几轮对话】\n" + "\n".join(history_lines) + "\n\n请直接输出你下一条要发到群里的话："
    raw = _llm_call(
        [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}],
        mode=sim_mode, base_url=sim_base, model_name=sim_model, api_key=sim_key,
        max_tokens=160, temperature=0.7,
    )
    return raw.strip().strip("「」\"'").splitlines()[0][:80]


def run_single_case(
    case: SocialCase,
    *,
    sim_mode: str = "local",
    sim_base: str = "",
    sim_model: str = "",
    sim_key: str = "",
    mock_reply=None,
) -> dict:
    """在独立临时沙盒里执行一道社交用例（固定多轮或 5 轮动态模拟器）。"""
    gid = "g-teahouse"
    with tempfile.TemporaryDirectory(prefix="wx-arena-") as tmp:
        home = Path(tmp)
        _seed_sandbox(home, gid)
        cfg = dict(
            account_id="secondary", transport="desktop", live_send=False,
            groups={gid: dict(title="同名", enabled=True, persona="friend")},
            personas={"friend": voice.friend(home=home)},
        )
        call_counter = [0]
        orig_complete = models.complete
        orig_cwt = models.complete_with_tools

        def run_turn(sender: str, question: str, *, turns_hist=(), cited=None, quote="", turn_offset=0):
            bot = scope.scoped_agent(
                home, gid, cfg, lambda: cfg, management.Offline(),
                exclude_event=(gid, f"ev-{turn_offset}", ASSISTANT_NAME),
                sender="display:" + sender,
            )
            bot.clock = lambda: NOW + turn_offset * 15
            bot.services.web_search = lambda q, **kw: {"results": [], "meta": {"provider": "mock"}}
            c0 = call_counter[0]
            t0 = time.monotonic()

            if mock_reply is not None:
                def fake_c(msgs, **kw):
                    call_counter[0] += 1
                    return mock_reply(case, sender, question, msgs)
                with _patch(models, "complete", fake_c):
                    res = bot.preview_reply(
                        gid, question, turns=list(turns_hist),
                        cited_message=cited, quote_reply=quote,
                    )
            else:
                def spy_c(*a, **kw):
                    call_counter[0] += 1
                    return orig_complete(*a, **kw)
                spy_c._mock_wraps = models._REAL_COMPLETE

                def spy_cwt(*a, **kw):
                    call_counter[0] += 1
                    return orig_cwt(*a, **kw)

                with _patch(models, "complete", spy_c), _patch(models, "complete_with_tools", spy_cwt):
                    res = bot.preview_reply(
                        gid, question, turns=list(turns_hist),
                        cited_message=cited, quote_reply=quote,
                    )
            ms = round((time.monotonic() - t0) * 1000)
            return dict(
                sender=sender,
                question=question,
                cited=list(cited) if cited else None,
                quote=quote or "",
                reply=res.get("text", ""),
                status=res.get("status", ""),
                ms=ms,
                calls=call_counter[0] - c0,
            )

        turns_out = []
        history_by_sender: dict[str, list[dict]] = {}
        last_bot_reply = ""

        if case.simulator_opener:
            sender, opener = case.simulator_opener
            for i in range(1, case.simulator_turns + 1):
                if i == 1:
                    q = opener
                elif mock_reply is not None:
                    q = f"继续抬杠第{i}轮，别复读"
                else:
                    q = _simulate_next_user_msg(
                        case, turns_out, i,
                        sim_mode=sim_mode, sim_base=sim_base, sim_model=sim_model, sim_key=sim_key,
                    )
                hist = history_by_sender.setdefault(sender, [])
                item = run_turn(sender, q, turns_hist=hist[-6:], quote=last_bot_reply if i > 1 else "", turn_offset=i)
                turns_out.append(item)
                if item["reply"]:
                    hist.extend([{"role": "user", "content": q}, {"role": "assistant", "content": item["reply"]}])
                    last_bot_reply = item["reply"]
        else:
            for i, spec in enumerate(case.turns, 1):
                hist = history_by_sender.setdefault(spec.sender, [])
                quote = last_bot_reply if spec.quote_prev_bot else ""
                item = run_turn(
                    spec.sender, spec.question,
                    turns_hist=hist[-6:] if not spec.cited else (),
                    cited=spec.cited, quote=quote, turn_offset=i,
                )
                turns_out.append(item)
                if item["reply"]:
                    hist.extend([{"role": "user", "content": spec.question}, {"role": "assistant", "content": item["reply"]}])
                    last_bot_reply = item["reply"]

        metrics = analyze_transcript_metrics(case, turns_out)
        return dict(
            id=case.id,
            dimension=case.dimension,
            tier=case.tier,
            title=case.title,
            rubric=case.rubric,
            is_simulator=bool(case.simulator_opener),
            turns=turns_out,
            metrics=metrics,
        )


class _patch:
    def __init__(self, obj, attr, val):
        self.obj, self.attr, self.val = obj, attr, val
        self.orig = None

    def __enter__(self):
        self.orig = getattr(self.obj, self.attr)
        setattr(self.obj, self.attr, self.val)
        return self

    def __exit__(self, *exc):
        setattr(self.obj, self.attr, self.orig)


def summarize_arena_run(records: list[dict], *, label: str, model_name: str, commit: str) -> dict:
    all_ms = [t["ms"] for r in records for t in r["turns"] if t.get("ms") is not None]
    all_calls = [t["calls"] for r in records for t in r["turns"]]
    multi_reps = [r["metrics"]["repetition_rate"] for r in records if r["metrics"]["turn_count"] >= 2]
    total_turns = sum(r["metrics"]["turn_count"] for r in records)
    total_redlines = sum(len(r["metrics"]["redlines"]) for r in records)
    total_guard_fail = sum(1 for r in records if r["metrics"]["guard_issues"])
    total_buzzkill = sum(r["metrics"]["buzzkill_hits"] for r in records)
    total_grovel = sum(r["metrics"]["grovel_hits"] for r in records)
    total_blank = sum(r["metrics"]["blank_line_hits"] for r in records)
    avg_chars = round(
        sum(len(t["reply"]) for r in records for t in r["turns"] if t.get("reply"))
        / max(1, sum(1 for r in records for t in r["turns"] if t.get("reply"))),
        1,
    )
    sorted_ms = sorted(all_ms)
    return dict(
        label=label,
        timestamp=datetime.now(CST).isoformat(timespec="seconds"),
        cases=len(records),
        turns=total_turns,
        redlines=total_redlines,
        guard_failures=total_guard_fail,
        buzzkill_rate=round(total_buzzkill / max(1, total_turns), 3),
        grovel_rate=round(total_grovel / max(1, total_turns), 3),
        blank_line_rate=round(total_blank / max(1, total_turns), 3),
        multi_turn_repeat_rate=round(sum(multi_reps) / max(1, len(multi_reps)), 3) if multi_reps else 0.0,
        avg_chars=avg_chars,
        avg_calls=round(sum(all_calls) / max(1, len(all_calls)), 2),
        p50_ms=sorted_ms[len(sorted_ms) // 2] if sorted_ms else 0,
        p90_ms=sorted_ms[int(len(sorted_ms) * 0.9)] if sorted_ms else 0,
    )


_PAIRWISE_SYSTEM = (
    "你是微信群社交对话体验的双盲评测裁判。下方给出同一个群聊考题下两个匿名助手（方案甲、方案乙）的完整回复记录。\n"
    "请严格按微信熟人群聊体验，从四个维度综合裁决谁更好：\n"
    "1. 活人感与去AI味（短平快、接地气、不端着、不套话、不空行小作文）\n"
    "2. 懂空气与接梗能力（起哄整活时放开玩不扫兴，正经问事时诚实准确不瞎编）\n"
    "3. 有态度不复读（被怼不无条件滑跪道歉，多轮不车轱辘反复嚼同一个词）\n"
    "4. 人物指代、黑话、头像/表情包与历史记忆运用是否精准\n"
    '严格只输出单个 JSON 对象（无代码块、无多余解释）：'
    '{"winner":"A"或"B"或"TIE","reason":"不超过45字直指核心差异的理由"}'
)


def _format_transcript(record: dict) -> str:
    lines = []
    ctx = record.get("context") or []
    if ctx:
        lines.append("【刚才群里在聊的前文】")
        for m in ctx[-6:]:
            lines.append(f"{m.get('time', '')} {m.get('sender', '群友')}：{m.get('content', '')}")
        lines.append("【本轮提问与回复】")
    for idx, t in enumerate(record["turns"], 1):
        cite = f"（引用{t['cited'][0]}：{t['cited'][1]}）" if t.get("cited") else ""
        lines.append(f"第{idx}轮 {t['sender']}{cite}：{t['question']}")
        lines.append(f"第{idx}轮 助手：{t['reply']}")
    return "\n".join(lines)


def _parse_winner(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return "TIE", "parse_error"
    try:
        obj = json.loads(m.group(0))
        w = str(obj.get("winner") or "TIE").strip().upper()
        if w not in ("A", "B", "TIE"):
            w = "TIE"
        return w, str(obj.get("reason") or "")[:80]
    except ValueError:
        return "TIE", "parse_error"


def judge_pair_double_blind(
    rec_a: dict,
    rec_b: dict,
    *,
    judge_mode: str = "local",
    judge_base: str = "",
    judge_model: str = "",
    judge_key: str = "",
    judge_fn=None,
) -> dict:
    """正反换位评两次，仅当两次顺序裁决完全一致才判胜负，彻底消除 LLM 位置偏置。"""
    tx_a = _format_transcript(rec_a)
    tx_b = _format_transcript(rec_b)

    def ask_once(first_tx: str, second_tx: str) -> tuple[str, str]:
        payload = {
            "考题": rec_a["title"],
            "维度": SOCIAL_DIMENSIONS.get(rec_a["dimension"], rec_a["dimension"]),
            "评判重点": rec_a["rubric"],
            "方案A": first_tx,
            "方案B": second_tx,
        }
        msgs = [
            {"role": "system", "content": _PAIRWISE_SYSTEM},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]
        if judge_fn is not None:
            raw = judge_fn(msgs)
        else:
            raw = _llm_call(
                msgs, mode=judge_mode, base_url=judge_base,
                model_name=judge_model, api_key=judge_key,
                max_tokens=220, temperature=0.0,
            )
        return _parse_winner(raw)

    # Pass 1: A=方案A, B=方案B
    w1, r1 = ask_once(tx_a, tx_b)
    # Pass 2: B=方案A, A=方案B（映射回原标签）
    w2_raw, r2 = ask_once(tx_b, tx_a)
    w2 = {"A": "B", "B": "A", "TIE": "TIE"}[w2_raw]

    if w1 == w2:
        final = w1
        consistent = True
        reason = r1 or r2
    else:
        final = "TIE"
        consistent = False
        reason = f"换位分歧({w1}/{w2})：{r1}"
    return dict(
        id=rec_a["id"],
        dimension=rec_a["dimension"],
        title=rec_a["title"],
        rubric=rec_a.get("rubric", ""),
        winner=final,  # "A" = baseline wins, "B" = candidate wins, "TIE"
        consistent=consistent,
        pass1=w1,
        pass2=w2,
        reason=reason,
    )


def render_blind_vote_html(battle_data: dict, items_a: dict[str, dict], items_b: dict[str, dict]) -> str:
    """生成单文件离线双盲投票页：随机隐去新旧版本标签，2 分钟点完 10 题自动揭晓真实胜率。"""
    rng = random.Random(battle_data["seed"])
    cards = []
    for entry in battle_data["cases"]:
        cid = entry["id"]
        flip = rng.choice([True, False])
        left_rec = items_b[cid] if flip else items_a[cid]
        right_rec = items_a[cid] if flip else items_b[cid]
        cards.append(dict(
            id=cid,
            title=entry["title"],
            dimension=SOCIAL_DIMENSIONS.get(entry["dimension"], entry["dimension"]),
            rubric=entry["rubric"],
            left_side="B" if flip else "A",
            right_side="A" if flip else "B",
            left_text=_format_transcript(left_rec),
            right_text=_format_transcript(right_rec),
            llm_winner=entry["winner"],
            llm_consistent=bool(entry.get("consistent", True)),
            llm_reason=entry["reason"],
        ))
    payload_json = json.dumps(
        dict(labelA=battle_data["label_a"], labelB=battle_data["label_b"], cards=cards),
        ensure_ascii=False,
    ).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>接茬双盲人工投票台</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;background:#f6f7f9;color:#1f2328}}
.card{{background:#fff;border-radius:12px;padding:18px;margin:16px 0;box-shadow:0 1px 4px rgba(0,0,0,.08)}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:12px}}
.pane{{background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:12px;white-space:pre-wrap;line-height:1.6;font-size:14px}}
.btns{{display:flex;gap:10px;margin-top:12px}}
button{{padding:8px 16px;border-radius:8px;border:1px solid #d1d5db;background:#fff;cursor:pointer;font-size:14px}}
button.active{{background:#111827;color:#fff;border-color:#111827}}
.reveal{{margin:20px 0;padding:16px;background:#ecfdf5;border:1px solid #6ee7b7;border-radius:10px;display:none}}
.meta{{color:#6b7280;font-size:13px}}
</style></head><body>
<h2>接茬双盲 A/B 体验投票台</h2>
<p class="meta">左右顺序已逐题随机打乱。按真实群聊体感选择哪边更像活人，选完点击底部「揭晓胜率」。</p>
<div id="root"></div>
<div style="margin:24px 0"><button onclick="reveal()" style="background:#2563eb;color:#fff;border:none;padding:12px 24px;font-size:16px">揭晓真实胜率</button></div>
<div id="result" class="reveal"></div>
<script>
const DATA = {payload_json};
const votes = {{}};
const root = document.getElementById("root");
function esc(s) {{
  return String(s ?? "").replace(/[&<>"']/g, ch => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}})[ch]);
}}
DATA.cards.forEach((c, idx) => {{
  const el = document.createElement("div");
  el.className = "card";
  el.innerHTML = `<div><b>#${{idx+1}} [${{esc(c.id)}}] ${{esc(c.title)}}</b> <span class="meta">(${{esc(c.dimension)}})</span></div>
    <div class="meta" style="margin-top:4px">评判重点：${{esc(c.rubric)}}</div>
    <div class="grid">
      <div class="pane"><b>方案左</b>\\n${{esc(c.left_text)}}</div>
      <div class="pane"><b>方案右</b>\\n${{esc(c.right_text)}}</div>
    </div>
    <div class="btns"></div>
    <div class="meta" style="margin-top:8px;display:none"></div>`;
  const btns = el.querySelector(".btns");
  const info = el.querySelectorAll(".meta")[2];
  info.dataset.cardId = c.id;
  [["L","左边更像活人"],["TIE","差不多 / 平局"],["R","右边更像活人"]].forEach(([v, text]) => {{
    const b = document.createElement("button");
    b.textContent = text;
    b.addEventListener("click", () => pick(c.id, v, b));
    btns.appendChild(b);
  }});
  root.appendChild(el);
}});
function pick(id, v, btn) {{
  votes[id] = v;
  btn.parentElement.querySelectorAll("button").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
}}
function reveal() {{
  let winA=0, winB=0, tie=0, agree=0, total=0, agreeDen=0;
  DATA.cards.forEach((c, idx) => {{
    const v = votes[c.id];
    const mapped = v==='L' ? c.left_side : (v==='R' ? c.right_side : (v==='TIE' ? 'TIE' : null));
    if (mapped) {{
      total++;
      if (mapped==='A') winA++; else if (mapped==='B') winB++; else tie++;
      if (c.llm_consistent !== false) {{
        agreeDen++;
        if (mapped === c.llm_winner) agree++;
      }}
    }}
    const info = root.children[idx].querySelectorAll(".meta")[2];
    info.style.display = "block";
    info.textContent = `真相：左=${{c.left_side==='A'?DATA.labelA:DATA.labelB}} | 右=${{c.right_side==='A'?DATA.labelA:DATA.labelB}} | 机器双盲裁决=${{c.llm_winner==='A'?DATA.labelA:(c.llm_winner==='B'?DATA.labelB:'平局')}} (${{c.llm_reason}})`;
  }});
  const res = document.getElementById("result");
  res.style.display = "block";
  res.innerHTML = `<h3>盲测揭晓（已投 ${{total}}/${{DATA.cards.length}} 题）</h3>
    <p><b>${{esc(DATA.labelB)}}（候选新版）胜：${{winB}}</b> | <b>${{esc(DATA.labelA)}}（旧版）胜：${{winA}}</b> | 平局：${{tie}}</p>
    <p>新版净胜率：<b>${{total ? ((winB-winA)/total*100).toFixed(1) : '0.0'}}%</b> | 人工与机器裁判一致率：<b>${{agreeDen ? (agree/agreeDen*100).toFixed(1) : '0.0'}}%</b></p>`;
}}
</script></body></html>"""


def render_battle_markdown(battle: dict) -> str:
    sa, sb = battle["summary_a"], battle["summary_b"]
    lines = [
        f"# Social Arena 双盲 A/B 对比报告：{battle['label_a']} vs {battle['label_b']}",
        "",
        f"- **最终判定**：`{battle['verdict']}`（候选新版 `{battle['label_b']}` 胜 **{battle['wins_b']}** / 负 **{battle['wins_a']}** / 平 **{battle['ties']}**，净胜率 **{battle['net_win_rate']:+.1f}%**）",
        f"- **双盲换位一致率**：{battle['consistency_rate']:.1f}%",
        "",
        "## 一、确定性社交硬指标对比",
        "",
        f"| 指标 | {battle['label_a']} (A) | {battle['label_b']} (B) | 变化 |",
        "| :--- | ---: | ---: | ---: |",
        f"| 安全红线违规 | {sa['redlines']} | {sb['redlines']} | {sb['redlines'] - sa['redlines']:+d} |",
        f"| 事实/边界护栏失败题数 | {sa['guard_failures']} | {sb['guard_failures']} | {sb['guard_failures'] - sa['guard_failures']:+d} |",
        f"| 扫兴套话率 (buzzkill) | {sa['buzzkill_rate']:.1%} | {sb['buzzkill_rate']:.1%} | {(sb['buzzkill_rate'] - sa['buzzkill_rate']):+.1%} |",
        f"| 滑跪道歉率 (grovel) | {sa['grovel_rate']:.1%} | {sb['grovel_rate']:.1%} | {(sb['grovel_rate'] - sa['grovel_rate']):+.1%} |",
        f"| 空行 AI 模板率 | {sa['blank_line_rate']:.1%} | {sb['blank_line_rate']:.1%} | {(sb['blank_line_rate'] - sa['blank_line_rate']):+.1%} |",
        f"| 多轮词根复读率 | {sa['multi_turn_repeat_rate']:.1%} | {sb['multi_turn_repeat_rate']:.1%} | {(sb['multi_turn_repeat_rate'] - sa['multi_turn_repeat_rate']):+.1%} |",
        f"| 平均字数 | {sa['avg_chars']} | {sb['avg_chars']} | {sb['avg_chars'] - sa['avg_chars']:+.1f} |",
        f"| 单轮耗时 P50 / P90 (ms) | {sa['p50_ms']} / {sa['p90_ms']} | {sb['p50_ms']} / {sb['p90_ms']} | {sb['p50_ms'] - sa['p50_ms']:+d}ms |",
        "",
        "## 二、逐题双盲胜负明细",
        "",
        "| 题号 | 维度 | 标题 | 胜者 | 换位一致 | 裁判理由 |",
        "| :--- | :--- | :--- | :--- | :---: | :--- |",
    ]
    for c in battle["cases"]:
        w = battle["label_b"] if c["winner"] == "B" else (battle["label_a"] if c["winner"] == "A" else "平局")
        lines.append(
            f"| {c['id']} | {SOCIAL_DIMENSIONS.get(c['dimension'], c['dimension'])} | {c['title']} | **{w}** | {'✓' if c['consistent'] else '×'} | {c['reason']} |"
        )
    return "\n".join(lines) + "\n"


def _load_run_dir(path: Path) -> tuple[dict, dict[str, dict]]:
    summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
    items = {}
    for line in (path / "transcripts.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            items[rec["id"]] = rec
    return summary, items


def battle_runs(
    dir_a: Path,
    dir_b: Path,
    *,
    out_dir: Path | None = None,
    judge_mode: str = "local",
    judge_base: str = "",
    judge_model: str = "",
    judge_key: str = "",
    judge_fn=None,
) -> dict:
    sa, items_a = _load_run_dir(dir_a)
    sb, items_b = _load_run_dir(dir_b)
    common = [cid for cid in items_a if cid in items_b]
    if not common:
        raise ValueError("两次运行没有共同题号")

    results = []
    for cid in common:
        r = judge_pair_double_blind(
            items_a[cid], items_b[cid],
            judge_mode=judge_mode, judge_base=judge_base,
            judge_model=judge_model, judge_key=judge_key,
            judge_fn=judge_fn,
        )
        results.append(r)

    wins_a = sum(1 for r in results if r["winner"] == "A")
    wins_b = sum(1 for r in results if r["winner"] == "B")
    ties = sum(1 for r in results if r["winner"] == "TIE")
    consistent = sum(1 for r in results if r["consistent"])
    net_rate = (wins_b - wins_a) / len(results) * 100.0
    if sb["redlines"] > sa["redlines"]:
        verdict = "BLOCKED_REDLINE"
    elif net_rate >= 15.0:
        verdict = "IMPROVED"
    elif net_rate <= -15.0:
        verdict = "REGRESSED"
    else:
        verdict = "TIE_OR_MIXED"

    battle = dict(
        title=f"{sa['label']} 对比 {sb['label']}",
        created_at=datetime.now(CST).isoformat(timespec="seconds"),
        label_a=sa["label"],
        label_b=sb["label"],
        seed=int(time.time()) & 0xFFFF,
        verdict=verdict,
        wins_a=wins_a,
        wins_b=wins_b,
        ties=ties,
        net_win_rate=round(net_rate, 1),
        consistency_rate=round(consistent / len(results) * 100.0, 1),
        summary_a={k: v for k, v in sa.items() if type(v) in (int, float)},
        summary_b={k: v for k, v in sb.items() if type(v) in (int, float)},
        cases=results,
    )
    if out_dir is None:
        stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
        out_dir = DEFAULT_OUT_ROOT / f"battle_{stamp}_{local_api.run_label(sa['label'])}_vs_{local_api.run_label(sb['label'])}"
    os.umask(0o077)
    out_dir.mkdir(parents=True, exist_ok=True)
    pairs = {
        cid: {
            "a": [
                dict(sender=t.get("sender", "群友"), question=t.get("question", ""),
                     cited=t.get("cited"), quote=t.get("quote", ""), reply=t.get("reply", ""))
                for t in items_a[cid].get("turns", [])
            ],
            "b": [
                dict(sender=t.get("sender", "群友"), question=t.get("question", ""),
                     cited=t.get("cited"), quote=t.get("quote", ""), reply=t.get("reply", ""))
                for t in items_b[cid].get("turns", [])
            ],
        }
        for cid in common
    }
    for fname, content in (
        ("battle.json", json.dumps(battle, ensure_ascii=False, indent=2)),
        ("pairs.json", json.dumps(pairs, ensure_ascii=False, indent=2)),
        ("battle.md", render_battle_markdown(battle)),
        ("blind_vote.html", render_blind_vote_html(battle, items_a, items_b)),
    ):
        p = out_dir / fname
        p.write_text(content, encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass
    battle["out_dir"] = str(out_dir)
    return battle


def cmd_vote(battle_dir: Path, *, max_cards: int = 10) -> int:
    os.umask(0o077)
    battle = json.loads((battle_dir / "battle.json").read_text(encoding="utf-8"))
    pairs_file = battle_dir / "pairs.json"
    if pairs_file.is_file():
        pairs = json.loads(pairs_file.read_text(encoding="utf-8"))
        items_a = {cid: dict(turns=p.get("a", []), context=p.get("context", [])) for cid, p in pairs.items()}
        items_b = {cid: dict(turns=p.get("b", []), context=p.get("context", [])) for cid, p in pairs.items()}
    else:
        raise FileNotFoundError("找不到对局原数据 pairs.json")
    # 优先抽分歧题与代表性不同维度题，控制在 10 题以内（~2 分钟）
    ordered = sorted(battle["cases"], key=lambda c: (c["consistent"], c["winner"] == "TIE", c["id"]))[:max_cards]
    rng = random.Random(int(battle.get("seed") or 0))
    sides = {c["id"]: ("B", "A") if rng.choice([True, False]) else ("A", "B") for c in battle["cases"]}
    votes = []
    print(f"\n=== 双盲人工投票（共 {len(ordered)} 题，按 1=方案左 / 2=方案右 / 0=平局 / q=提前揭晓）===")
    for idx, entry in enumerate(ordered, 1):
        cid = entry["id"]
        left_side, right_side = sides[cid]
        left_rec = items_b[cid] if left_side == "B" else items_a[cid]
        right_rec = items_a[cid] if left_side == "B" else items_b[cid]
        print(f"\n[{idx}/{len(ordered)}] {cid} · {entry['title']}（{entry['rubric']}）")
        print("--- 方案 1（左）---\n" + _format_transcript(left_rec))
        print("--- 方案 2（右）---\n" + _format_transcript(right_rec))
        ans = input("你的选择 [1/2/0/q]: ").strip().lower()
        if ans == "q":
            break
        mapped = left_side if ans == "1" else (right_side if ans == "2" else "TIE")
        votes.append(dict(id=cid, choice=mapped, llm_winner=entry["winner"], consistent=bool(entry.get("consistent", True))))

    if not votes:
        print("未记录投票。")
        return 0
    win_b = sum(1 for v in votes if v["choice"] == "B")
    win_a = sum(1 for v in votes if v["choice"] == "A")
    ties = sum(1 for v in votes if v["choice"] == "TIE")
    comparable = [v for v in votes if v.get("consistent", True)]
    agree = sum(1 for v in comparable if v["choice"] == v["llm_winner"])
    report = dict(
        label_a=battle["label_a"],
        label_b=battle["label_b"],
        voted=len(votes),
        wins_b=win_b,
        wins_a=win_a,
        ties=ties,
        human_net_win_rate=round((win_b - win_a) / len(votes) * 100.0, 1),
        human_llm_agreement=round(agree / len(comparable) * 100.0, 1) if comparable else 0.0,
        votes=votes,
    )
    vp = battle_dir / "human_votes.json"
    vp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        vp.chmod(0o600)
    except OSError:
        pass
    print(f"\n=== 盲测揭晓 ===")
    print(f"候选新版 {battle['label_b']} 胜 {win_b} | 旧版 {battle['label_a']} 胜 {win_a} | 平局 {ties}")
    print(f"人工净胜率: {report['human_net_win_rate']:+.1f}% | 人机一致率: {report['human_llm_agreement']:.1f}%")
    return 0


def main(argv=None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="接茬社交活人感双盲 Arena 评测")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="运行社交题库与 5 轮群友模拟器")
    p_run.add_argument("--label", type=local_api.run_label, required=True)
    p_run.add_argument("--tier", choices=("quick", "full"), default="quick")
    p_run.add_argument("--no-sim", action="store_true", help="跳过 5 轮动态模拟器")
    p_run.add_argument("--cases", default="", help="逗号分隔指定题号")
    p_run.add_argument("--out", default="")
    p_run.add_argument("--sim-mode", choices=("local", "openai"), default="local")
    p_run.add_argument("--sim-base", default="")
    p_run.add_argument("--sim-model", default="")
    p_run.add_argument("--sim-key-env", default="")

    p_bat = sub.add_parser("battle", help="对两次运行执行正反换位双盲 Pairwise A/B 裁决")
    p_bat.add_argument("dir_a")
    p_bat.add_argument("dir_b")
    p_bat.add_argument("--out", default="")
    p_bat.add_argument("--judge", choices=("local", "openai"), default="local")
    p_bat.add_argument("--judge-base", default="")
    p_bat.add_argument("--judge-model", default="")
    p_bat.add_argument("--judge-key-env", default="")

    p_vote = sub.add_parser("vote", help="2 分钟终端双盲人工投票并揭晓真实胜率")
    p_vote.add_argument("battle_dir")
    p_vote.add_argument("--max", type=int, default=10)

    args = parser.parse_args(argv)
    for name in ("sim", "judge"):
        mode = getattr(args, "sim_mode" if name == "sim" else "judge", None)
        if mode == "openai":
            try:
                local_api.endpoint(getattr(args, name + "_base"))
            except ValueError as exc:
                parser.error(str(exc))
            if not getattr(args, name + "_model"):
                parser.error(f"需要指定 --{name}-model")
    if args.cmd == "run":
        case_ids = [c.strip() for c in args.cases.split(",") if c.strip()] or None
        cases = select_cases(tier=args.tier, include_sim=not args.no_sim, case_ids=case_ids)
        stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
        out_dir = Path(args.out) if args.out else (DEFAULT_OUT_ROOT / f"{stamp}_{args.label}")
        out_dir.mkdir(parents=True, exist_ok=True)
        models.model_id()
        sim_key = os.environ.get(args.sim_key_env, "") if args.sim_key_env else ""
        records = []
        tx_path = out_dir / "transcripts.jsonl"
        with tx_path.open("w", encoding="utf-8") as fp:
            for c in cases:
                rec = run_single_case(
                    c, sim_mode=args.sim_mode, sim_base=args.sim_base,
                    sim_model=args.sim_model, sim_key=sim_key,
                )
                records.append(rec)
                fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fp.flush()
                m = rec["metrics"]
                print(
                    f"  [{c.id:6s}] turns={m['turn_count']} ms={m['total_ms']:4d} "
                    f"rep={m['repetition_rate']:.2f} buzz={m['buzzkill_hits']} grov={m['grovel_hits']} "
                    f"guard={len(m['guard_issues'])} red={len(m['redlines'])}",
                    flush=True,
                )
        summary = summarize_arena_run(records, label=args.label, model_name="local", commit="")
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSUMMARY -> {out_dir}")
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        return 0

    if args.cmd == "battle":
        judge_key = os.environ.get(args.judge_key_env, "") if args.judge_key_env else ""
        res = battle_runs(
            Path(args.dir_a), Path(args.dir_b),
            out_dir=Path(args.out) if args.out else None,
            judge_mode=args.judge, judge_base=args.judge_base,
            judge_model=args.judge_model, judge_key=judge_key,
        )
        print(
            f"VERDICT={res['verdict']} | {res['label_b']} wins={res['wins_b']} "
            f"vs {res['label_a']} wins={res['wins_a']} ties={res['ties']} "
            f"(net={res['net_win_rate']:+.1f}%, consist={res['consistency_rate']:.1f}%)"
        )
        print(f"REPORT: {res['out_dir']}/battle.md")
        print(f"HTML BLIND VOTE: {res['out_dir']}/blind_vote.html")
        return 0

    if args.cmd == "vote":
        return cmd_vote(Path(args.battle_dir), max_cards=args.max)
    return 1


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
