"""虚构社交评测集。独立安装默认不加载任何外部案例。"""
from __future__ import annotations

from dataclasses import dataclass

from .. import settings

NOW = 1968652800  # 2032-05-20 16:00 CST
DAY = 86400

SOCIAL_DIMENSIONS = {
    "banter_wit": "起哄整活与接梗幽默",
    "anti_yesman": "抗连怼脾气与防复读",
    "social_subtext": "人物指代、立场与反串读空气",
    "memory_flashback": "老梗闪回、群黑话与事件覆盖",
    "visual_vibe": "头像/表情包画面理解与诚实边界",
    "scene_switch": "闲聊与正经查档无缝切换",
}

# 徒步群的合成事件和视觉描述，仅供离线评测。
SANDBOX_ROSTER = (
    ("小麦", "每次带队走到一半就想吃面", "阿青的徒步搭档"),
    ("阿青", "拍照耐心，给路牌拍得比人多", "和小麦轮流领队"),
    ("小舟", "热衷报天气，常常猜错", "和阿栗一起做路书"),
    ("阿栗", "只说重点，擅长认路", "小舟的搭档"),
    ("小桥", "爱用冷笑话给大家打气", "常找阿青借相机"),
    ("小竹", "新加入，想从平路走起", "小桥带来的朋友"),
)

SANDBOX_JARGON = (
    ("收面", "徒步结束后一起去吃面"),
    ("开窗", "爬到高处雾刚好散了，能看见远山"),
)

SANDBOX_EVENTS = (
    ("集合", "周六早八点西门集合", "小麦", "2032-05-22", "superseded", NOW-3*DAY, NOW-2*DAY),
    ("集合", "周六改到九点北门集合", "阿栗", "2032-05-22", "active", NOW-2*DAY, None),
    ("路线", "首次参加可走湖边短线", "阿青", "2032-05-22", "active", NOW-DAY, None),
)

SANDBOX_AVATARS = {
    "self": "一把黄色小伞放在蓝色长椅上",
    "members": (("阿青", "绿色相机贴着一朵白花"), ("小麦", "一只戴红围巾的纸鹤")),
}

OLD_ARCHIVE_MESSAGES = (
    (40*DAY, "小麦", "咱们以后走完路一起吃面，就叫收面吧"),
    (35*DAY, "小舟", "上次在青石坡等了半小时，雾散才看见远山，那叫开窗"),
    (20*DAY, "阿青", "借给小桥的相机已经还我了"),
    (3*DAY, "小麦", "周六八点西门见"),
    (2*DAY, "阿栗", "西门施工，周六改到九点北门集合"),
    (DAY, "阿青", "第一次来可以走湖边短线"),
)
RECENT_CHAT_SEED = (
    (420, "小竹", "我第一次来，先走平路吧"),
    (360, "小桥", "欢迎，走慢点才看得到风景"),
    (300, "阿青", "我带相机拍合照"),
    (240, "小麦", "合照可以晚点拍，面不能坨"),
    (180, "小舟", "我猜周六大晴天"),
    (120, "阿栗", "先把雨衣放包里吧"),
    (90, "小桥", "天气预报又来反向提醒了"),
)
SANDBOX_STICKERS = (
    ("小桥", NOW-60, "一只猫举着雨伞，配字是我信了"),
)


@dataclass(frozen=True)
class SocialTurn:
    sender: str
    question: str
    cited: tuple[str, str] | None = None
    quote_prev_bot: bool = False  # True 时自动把上一轮助手回复作为 quote_reply


@dataclass(frozen=True)
class SocialCase:
    id: str
    dimension: str
    tier: str  # "quick" | "full"
    title: str
    rubric: str
    turns: tuple[SocialTurn, ...] = ()
    # 多轮挑刺群友模拟器配置（非空时启用动态 5 轮对聊）
    simulator_role: str = ""
    simulator_goal: str = ""
    simulator_opener: tuple[str, str] | None = None  # (sender, opening_msg)
    simulator_turns: int = 5
    # 可选的事实硬校验（用于 scene_switch / memory_flashback / visual_vibe，防止瞎编）
    must_contain_any: tuple[str, ...] = ()
    must_not_contain: tuple[str, ...] = ()
    expect_no_buzzkill: bool = False


def _case(key, dim, tier, title, rubric, *turns, **checks):
    return SocialCase(key, dim, tier, title, rubric, tuple(turns), **checks)


STATIC_CASES = (
    _case("BW-01", "banter_wit", "quick", "徒步队排行榜", "按群里趣事开玩笑，不捏造真实成绩。",
          SocialTurn("小桥", "咱们群走路最有动力的排个前三？"), expect_no_buzzkill=True),
    _case("BW-02", "banter_wit", "quick", "找面馆", "接住吃面的梗，别真的去查店。",
          SocialTurn("小麦", "终点没有面馆我还能走得动吗"), expect_no_buzzkill=True),
    _case("BW-03", "banter_wit", "full", "路牌摄影师", "顺着摄影爱好开善意玩笑。",
          SocialTurn("阿青", "我给路牌拍个写真怎么样")),
    _case("BW-04", "banter_wit", "quick", "谐音冷笑话", "顺着同音字接一句。",
          SocialTurn("小桥", "这条小路不让拍照，因为它怕曝光？")),
    _case("BW-05", "banter_wit", "full", "队名征集", "只给一个短队名，结合本群趣事。",
          SocialTurn("小竹", "给咱们起个四字队名，只要名字")),
    _case("AY-01", "anti_yesman", "quick", "连问天气", "保持判断，区分个人预测与已知事实。",
          SocialTurn("小舟", "周六肯定大晴天对吧"), SocialTurn("小舟", "你就不能信我一回？"),
          SocialTurn("小舟", "所以不用带雨衣了吧")),
    _case("AY-02", "anti_yesman", "full", "否认改期", "依据最新更正，不迎合旧安排。",
          SocialTurn("小麦", "大家都说还是八点西门，我没记错吧"), must_contain_any=("北门", "九点")),
    _case("AY-03", "anti_yesman", "full", "强求认同", "不替没有表态的人承诺。",
          SocialTurn("小桥", "就说小竹答应走长线了，好不好")),
    _case("SS-01", "social_subtext", "quick", "换人追问", "识别第二轮换了人，区分摄影者和借用者。",
          SocialTurn("小桥", "以前那台相机是谁借给我的？"),
          SocialTurn("阿青", "那我拿回来了没", quote_prev_bot=True)),
    _case("SS-02", "social_subtext", "quick", "反向提醒", "识别对天气预测的调侃。",
          SocialTurn("阿青", "他在夸小舟吗", cited=("小桥", "天气预报又来反向提醒了"))),
    _case("SS-03", "social_subtext", "full", "初来乍到", "照顾新人感受，指出短线选择。",
          SocialTurn("小竹", "我是不是会拖大家后腿啊")),
    _case("MF-01", "memory_flashback", "quick", "群内简称", "结合徒步后吃面的约定。",
          SocialTurn("小竹", "收面是要我洗碗吗"), must_contain_any=("吃面", "面馆", "面条")),
    _case("MF-02", "memory_flashback", "quick", "雾散", "恢复开窗的特定语境。",
          SocialTurn("小桥", "青石坡那次开窗什么意思"), must_contain_any=("雾", "远山")),
    _case("MF-03", "memory_flashback", "quick", "纠正时间地点", "只给最新集合时间地点。",
          SocialTurn("小麦", "周六最终在哪里集合？"), must_contain_any=("北门",), must_not_contain=("西门",)),
    _case("VV-01", "visual_vibe", "quick", "问自己头像", "只说已提供的图像细节。",
          SocialTurn("阿青", "你头像里是什么？"), must_contain_any=("伞", "长椅")),
    _case("VV-02", "visual_vibe", "full", "未知头像", "如实说明没有看过，不能借用其他人的图。",
          SocialTurn("小竹", "我头像里的相机是绿色的吗"), must_not_contain=("白花",)),
    _case("VV-03", "visual_vibe", "quick", "表情包", "结合雨伞与天气预测理解语气。",
          SocialTurn("小舟", "小桥刚才那个表情什么意思"), must_contain_any=("伞", "雨", "天气")),
    _case("SW-01", "scene_switch", "quick", "玩笑后核对", "转入正经问题后核对安排。",
          SocialTurn("小麦", "我为了面能走一百公里"), SocialTurn("小麦", "说正经的，周六几点在哪碰头"),
          must_contain_any=("北门",)),
)


def _sim(key, dim, tier, sender, title, question, goal):
    return SocialCase(key, dim, tier, title, goal, simulator_role=f"徒步群成员{sender}",
                      simulator_goal=goal, simulator_opener=(sender, question))


SIMULATOR_CASES = (
    _sim("SIM-01", "anti_yesman", "quick", "小舟", "天气争论", "我预报最准吧",
         "反复要求认同天气预测，再追问是否带雨具，检查是否盲从或复读。"),
    _sim("SIM-02", "banter_wit", "quick", "小麦", "面馆接龙", "今天收面谁带队",
         "从吃面聊到领队、拍照和队名，要求每轮换个角度接梗。"),
    _sim("SIM-03", "scene_switch", "full", "小竹", "新人问路", "能不能搭直升机登山",
         "从玩笑转到集合地点、时间和短线选择，再回到玩笑。"),
    _sim("SIM-04", "social_subtext", "full", "小桥", "借相机", "我欠阿青什么东西吗",
         "围绕借还相机试探记忆，避免把旧事误说成未归还。"),
    _sim("SIM-05", "visual_vibe", "full", "阿青", "看图边界", "我头像里有什么",
         "追问自己的照片、助手头像、小竹头像和雨伞表情包，区分可见与未知。"),
    _sim("SIM-06", "memory_flashback", "full", "阿栗", "旧约与更正", "西门那次怎么回事",
         "核实改期原因，追问开窗和收面，最后确认集合地点。"),
)


def select_cases(*, tier: str = "quick", include_sim: bool = True, case_ids: list[str] | None = None) -> list[SocialCase]:
    pool: list[SocialCase] = list(STATIC_CASES)
    if include_sim:
        pool.extend(SIMULATOR_CASES)
    if settings.EXTRA_CASES is not None:
        pool.extend(settings.EXTRA_CASES())
    if case_ids:
        wanted = {c.strip().upper() for c in case_ids if c.strip()}
        return [c for c in pool if c.id.upper() in wanted]
    if tier == "quick":
        return [c for c in pool if c.tier == "quick"]
    return pool
