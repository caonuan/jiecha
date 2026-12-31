"""群聊社交状态层：场景气氛导演（起哄整活 vs 正经查档）、防复读记忆与短期情绪态度惯性。"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from . import sqlite_util
from .settings import ASSISTANT_NAME

DB_NAME = "social-state.sqlite3"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_social_state(
  group_id TEXT PRIMARY KEY,
  recent_replies TEXT NOT NULL DEFAULT '[]',
  speakers TEXT NOT NULL DEFAULT '{}',
  updated_at REAL NOT NULL DEFAULT 0
);
"""

_FACTUAL_CUE = re.compile(
    r"昨天|前天|昨晚|上周|上个月|去年|前年|几点|在哪|哪儿|多少钱|花了多少|原话|发言量|占比|排名第几|"
    r"查一下|搜一下|帮我查|帮我搜|联网|天气|新闻|发售|第几名|多少米|谁说了|有人发过|具体说了|发了啥|说过啥|只看|只查|"
    r"网名|微信名|微信昵称|群昵称|群名片|成员名单|花名册|画像|人物画像|完整画像|"
    r"(?:电影|豆瓣|票房|销量|显卡|手机|电脑|汽车|评分|口碑|市值|基金|股票).{0,6}(?:排行|打几分|排名)"
)
_BANTER_CUE = re.compile(
    r"排前三|排出来|排个榜|实力榜|综合实力|群里?排行|编个|贯口|roast|损他|损一下|损我|骂我|怼我|吐槽|吹水|"
    r"谁最有|谁是最|除了.{1,16}呢|第二第三|狗腿|说人话|对号入座|装逼|装有钱|装老板|气势|"
    r"(?:给我|给.{1,6}|颜值|头像|长相)打几分|"
    r"像人机|是不是\s*ai|人机|段子|夸夸我|锐评|评一下|捧臭脚|有矿|财力|谁最有钱",
    re.I,
)
_THIRD_PARTY_TARGET = re.compile(r"(?:他|她|他们|她们|这人|那人|这货|那货|这哥们|老板|领导|同事|甲方)")
_BOT_ADDRESSED = re.compile(r"你|助手|机器人|人机|ai|" + re.escape(ASSISTANT_NAME), re.I)
_TEASE_BOT = re.compile(
    r"狗腿|说人话|对号入座|人机|像ai|傻逼|弱智|智障|好蠢|好傻|太蠢|太傻|闭嘴|滚|废话|捧臭脚|拍马屁|胡说|瞎编|编得|敷衍|套话|跟傻子",
    re.I,
)
_PRAISE_BOT = re.compile(
    r"牛逼|厉害|懂事|聪明|笑死|好活|有点东西|666|nb|绝了|精准|一针见血|到位",
    re.I,
)
_QUOTED = re.compile(r"[「“\"]([^」”\"\n]{2,14})[」”\"]")
_CLICHE = re.compile(
    r"气[场势](?:先|已经)?拉满|一套一套的?|嘴上(?:功夫|实力)|家里现成的?|家里有矿|都在潜水|没法排|没这数据|哈哈行吧|顺手捧了一把"
)
_STOP = {
    "这个", "那个", "什么", "怎么", "还是", "就是", "其实", "感觉", "觉得", "群里", "大家",
    "刚才", "刚刚", "现在", "今天", "昨天", "明天", "一下", "一点", "有点", "不过", "但是",
    "因为", "所以", "如果", "虽然", "已经", "真的", "确实", "直接", "自己", "别人", "问题",
    "没有", "不是", "可以", "应该", "可能", "或者", "时候", "东西", "地方", "出来", "起来",
}

_REPLY_TTL = 900.0   # 15 分钟内的机器人发言参与防复读检测
_SPEAKER_TTL = 1800.0  # 30 分钟内的对人短期态度保持惯性


def classify_scene(question, *, cited="", quote="", window=None, message_window=False) -> str:
    """区分「起哄整活」「正经问事」「日常闲聊」，避免查档纪律压死娱乐场景幽默感。"""
    q = (question or "").strip()
    if message_window or window:
        return "factual"
    if _FACTUAL_CUE.search(q):
        return "factual"
    if _BANTER_CUE.search(q):
        return "banter"
    # 群友引用助手旧答来怼人/挑刺时也切入 banter 接招
    if quote and _TEASE_BOT.search(q):
        return "banter"
    return "casual"


def scene_directive(scene: str) -> str:
    if scene == "banter":
        return (
            "【当前气氛：群友起哄整活】放开按群里熟人印象和嘴炮节奏接梗互损、顺着起哄抖包袱，"
            "用公开的共同话题接梗，不拿身份、财务、健康、家庭或其他私事开玩笑。"
        )
    if scene == "factual":
        return "【当前气氛：正经问事】据实直接答，有记录就给准话，没翻到就直说没看到，不瞎编。"
    return ""


def _connect(home: Path, *, readonly: bool = False) -> sqlite3.Connection | None:
    path = Path(home) / DB_NAME
    return sqlite_util.open_db(
        path,
        readonly=readonly,
        timeout=3 if readonly else 5,
        busy_ms=3000 if readonly else 5000,
        schema=_SCHEMA if not readonly else None,
        schema_tag="social_state",
        check_table="group_social_state",
    )


def extract_avoid_phrases(replies: list[str], *, limit: int = 6, exclude: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """从助手近期 3-5 条发言里提取容易复读的梗词、引号片段和套话，供下一轮显式避开（自动跳过人名与当前提问核心词）。"""
    if not replies:
        return []
    found = []
    seen = set()
    excl_cf = {e.strip().casefold() for e in exclude if isinstance(e, str) and len(e.strip()) >= 2}

    def is_excluded(phrase: str) -> bool:
        pcf = phrase.casefold()
        return any(pcf == ex or pcf in ex or ex in pcf for ex in excl_cf)

    def add(phrase: str):
        p = phrase.strip(" ，,。！？!?、：:；;")
        if not 2 <= len(p) <= 14 or p in _STOP or p in seen or is_excluded(p):
            return
        seen.add(p)
        found.append(p)

    # 1. 优先抓最近回复里出现的引号梗和常见复读套话
    for text in reversed(replies[-4:]):
        for m in _QUOTED.finditer(text):
            add(m[1])
        for m in _CLICHE.finditer(text):
            add(m[0])

    # 2. 再抓跨 2 条回复重复出现的 2-4 字实词片段（真正已经在“复读”的词根/烂梗）
    if len(replies) >= 2:
        counts: dict[str, int] = {}
        for text in replies[-5:]:
            chunks = re.findall(r"[\u4e00-\u9fff]{2,6}", text)
            per_msg = set()
            for ch in chunks:
                for n in (4, 3, 2):
                    for i in range(0, len(ch) - n + 1):
                        sub = ch[i:i + n]
                        if sub not in _STOP and not any(c in "的了是在有就也都和与给把被让对跟向从到吧啊呢呀嘛哦哈" for c in sub):
                            per_msg.add(sub)
            for sub in per_msg:
                counts[sub] = counts.get(sub, 0) + 1
        repeated = [k for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0])) if v >= 2]
        for sub in repeated:
            if not any(sub in existing or existing in sub for existing in found):
                add(sub)
            if len(found) >= limit:
                break

    return found[:limit]


def _read_row(conn: sqlite3.Connection, group_id: str) -> tuple[list[dict], dict]:
    row = conn.execute(
        "SELECT recent_replies, speakers FROM group_social_state WHERE group_id=?",
        (group_id,),
    ).fetchone()
    if not row:
        return [], {}
    try:
        replies = json.loads(row["recent_replies"] or "[]")
        speakers = json.loads(row["speakers"] or "{}")
    except (ValueError, TypeError):
        return [], {}
    return (replies if isinstance(replies, list) else []), (speakers if isinstance(speakers, dict) else {})


def _load_state(home: Path, group_id: str) -> tuple[list[dict], dict]:
    try:
        conn = _connect(home, readonly=True)
    except (sqlite3.Error, PermissionError):
        return [], {}
    if conn is None:
        return [], {}
    try:
        with closing(conn):
            return _read_row(conn, group_id)
    except (sqlite3.Error, ValueError, TypeError):
        return [], {}


def _atomic_update(home: Path, group_id: str, now: float, mutator):
    """单连接 BEGIN IMMEDIATE 原子读改写，彻底消除并发丢失更新。"""
    try:
        conn = _connect(home, readonly=False)
    except (sqlite3.Error, PermissionError):
        return None
    if conn is None:
        return None
    try:
        with closing(conn):
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                replies, speakers = _read_row(conn, group_id)
                new_replies, new_speakers, ret = mutator(replies, speakers)
                conn.execute(
                    """INSERT INTO group_social_state(group_id,recent_replies,speakers,updated_at)
                       VALUES(?,?,?,?)
                       ON CONFLICT(group_id) DO UPDATE SET
                         recent_replies=excluded.recent_replies,
                         speakers=excluded.speakers,
                         updated_at=excluded.updated_at""",
                    (
                        group_id,
                        json.dumps(new_replies[-6:], ensure_ascii=False),
                        json.dumps(new_speakers, ensure_ascii=False),
                        float(now),
                    ),
                )
                conn.execute("COMMIT")
                return ret
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    except sqlite3.Error:
        return None


def _is_bot_directed(question: str, *, quoted_bot: bool = False) -> bool:
    q = question or ""
    if quoted_bot or _BOT_ADDRESSED.search(q):
        return True
    # 明确在喷第三人称（如"他好蠢/老板傻逼"）且未点助手时，不算在怼助手
    return not bool(_THIRD_PARTY_TARGET.search(q))


def _next_speaker_state(speakers: dict, skey: str, question: str, now: float, *, quoted_bot: bool = False) -> tuple[dict, dict]:
    cleaned = {
        k: v for k, v in speakers.items()
        if isinstance(v, dict) and 0 <= now - float(v.get("ts") or 0) <= _SPEAKER_TTL
    }
    cur = dict(cleaned.get(skey) or {"teased": 0, "praised": 0, "ts": now})
    q = question or ""
    directed = _is_bot_directed(q, quoted_bot=quoted_bot)
    if directed and _TEASE_BOT.search(q):
        cur["teased"] = min(4, int(cur.get("teased") or 0) + 1)
        cur["praised"] = 0
    elif directed and _PRAISE_BOT.search(q):
        cur["praised"] = min(3, int(cur.get("praised") or 0) + 1)
        cur["teased"] = max(0, int(cur.get("teased") or 0) - 1)
    else:
        cur["teased"] = max(0, int(cur.get("teased") or 0) - 1)
        cur["praised"] = 0
    cur["ts"] = float(now)
    cleaned[skey] = cur
    if len(cleaned) > 40:
        oldest = sorted(cleaned.items(), key=lambda kv: float(kv[1].get("ts") or 0))
        cleaned = dict(oldest[-30:])
    return cleaned, cur


def _attitude_hint(cur: dict) -> str:
    if cur["teased"] >= 2:
        return "你刚被这位群友连续怼了好几句，带点小脾气和幽默感嘴硬反呛或反将一军，绝不继续低头滑跪道歉。"
    if cur["teased"] == 1:
        return "这位群友刚怼了你一句，顺口自嘲或嘴硬反调侃一句，别直接怂着道歉。"
    if cur["praised"] >= 1:
        return "刚被对方夸了一句，可以顺口微得意半句但保持松弛。"
    return ""


def observe_and_hint(
    home: Path | None,
    group_id: str,
    speaker_key: str,
    question: str,
    now: float,
    *,
    scene: str = "casual",
    turns: list | None = None,
    commit: bool = True,
    exclude_names=(),
    quoted_bot: bool = False,
) -> dict:
    """读取本群短期社交状态，返回防复读词表与态度惯性；commit=False 时只读不写库（供发送前草稿与试聊使用）。"""
    out = {"anti_repeat": [], "attitude": ""}
    if not group_id or scene == "factual":
        return out

    skey = (speaker_key or "").strip().casefold()[:64]
    cur_state = None
    if home and commit and skey:
        def _mut(replies_raw, speakers):
            new_speakers, cur = _next_speaker_state(speakers, skey, question, now, quoted_bot=quoted_bot)
            return replies_raw, new_speakers, (replies_raw, cur)

        res = _atomic_update(Path(home), group_id, now, _mut)
        if res is not None:
            replies_raw, cur_state = res
        else:
            replies_raw, speakers = _load_state(Path(home), group_id)
            _, cur_state = _next_speaker_state(speakers, skey, question, now, quoted_bot=quoted_bot)
    else:
        replies_raw, speakers = _load_state(Path(home), group_id) if home else ([], {})
        if skey:
            _, cur_state = _next_speaker_state(speakers, skey, question, now, quoted_bot=quoted_bot)

    recent_texts = [
        item["text"]
        for item in replies_raw
        if isinstance(item, dict) and isinstance(item.get("text"), str)
        and 0 <= now - float(item.get("ts") or 0) <= _REPLY_TTL
    ]
    for m in (turns or ())[-6:]:
        if isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("content"), str):
            txt = m["content"].strip()
            if txt and txt not in recent_texts:
                recent_texts.append(txt)

    # 排除群成员名和当前提问里的关键词，避免防复读误伤当前话题主语
    q_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,6}", question or ""))
    exclude_set = set(exclude_names or ()) | q_tokens
    out["anti_repeat"] = extract_avoid_phrases(recent_texts, exclude=exclude_set)
    if cur_state is not None:
        out["attitude"] = _attitude_hint(cur_state)
    return out


def commit_turn(
    home: Path | None,
    group_id: str,
    speaker_key: str,
    question: str,
    reply_text: str,
    now: float,
    *,
    scene: str = "casual",
    quoted_bot: bool = False,
):
    """在真实群聊确认发送成功后，单事务原子提交发言人情绪更新与本轮回复防复读记录。"""
    if not home or not group_id or not isinstance(reply_text, str) or not reply_text.strip():
        return
    skey = (speaker_key or "").strip().casefold()[:64]

    def _mut(replies_raw, speakers):
        kept = [
            item for item in replies_raw
            if isinstance(item, dict) and 0 <= now - float(item.get("ts") or 0) <= _REPLY_TTL
        ]
        kept.append({"ts": float(now), "text": reply_text.strip()[:260]})
        if skey and scene != "factual":
            new_speakers, _ = _next_speaker_state(speakers, skey, question, now, quoted_bot=quoted_bot)
        else:
            new_speakers = speakers
        return kept[-6:], new_speakers, None

    _atomic_update(Path(home), group_id, now, _mut)


def record_reply(home: Path | None, group_id: str, reply_text: str, now: float):
    """记录助手最新发出的回复，供后续轮次防复读与情绪连贯。"""
    if not home or not group_id or not isinstance(reply_text, str) or not reply_text.strip():
        return

    def _mut(replies_raw, speakers):
        kept = [
            item for item in replies_raw
            if isinstance(item, dict) and 0 <= now - float(item.get("ts") or 0) <= _REPLY_TTL
        ]
        kept.append({"ts": float(now), "text": reply_text.strip()[:260]})
        return kept[-6:], speakers, None

    _atomic_update(Path(home), group_id, now, _mut)
