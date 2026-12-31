"""群画像的证据选择。归属判断由抽样、保存和重新读取共用。"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from itertools import combinations
from typing import NamedTuple

# 先找低频身份线索，再给各时段的一般发言留位置，避免长文或复读淹没短句。
_IDENTITY = re.compile(r"我叫|本名|真名|姓名|全名|名字[是叫]|叫我|喊我|外号|绰号|昵称|大名")
_LIFE = re.compile(r"我(?:在|住|是|家|做|以前|现在|今年|毕业|负责|老家|公司|这边)|工作|上班|职业|专业|同事|大学|搬家|出差|下班|学校|老家|宿舍|合租|出租屋|通勤|导师|论文|加班|甲方|组长")
_HOBBY = re.compile(r"喜欢|爱好|热爱|沉迷|擅长|经常|一直在|每周|每天|周末|我(?:玩|爱|看|用|买|学|练|去)|比赛|推荐|收藏")
_ATTITUDE = re.compile(
    r"觉得|其实|说实话|讲真|确实|不一定|没必要|离谱|无语|搞笑|绷不住|笑死|吐槽|服了|救命|后悔|"
    r"建议|不如|要不|还是|因为|所以|但是|不过|如果|可以|先|帮|我来|哈哈|狗头|旺柴|反串|人设|摆烂|[！?？]"
)
_END = r"(?=$|[\s,，.。:：!！?？、;；~～])"


def norm(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


# 只用来判断能否当作个人画像依据。保留原始消息和实际发送账号，绝不将台词改归另一个人。
_ROLE = re.compile(
    r"(?:^|\n)\s*(?:[「“【\[]?([\w·]{1,5})[」”】\]]?\s*[:：](?!//)|"
    r".{1,12}(?:的日记|内心独白|内心os|的自述|如是说)[：:，,\n])", re.I)
_IMITATION = re.compile(
    r"(?:模仿|扮演|假装(?:我是|自己是)|假如我是|如果我是|换成我是|代入一下|学一下).{1,20}[：:，,\n「“]|"
    r"(?:用|以|借|按).{1,16}(?:口吻|口气|语气|视角)|(?:帮|替|代).{1,10}(?:转发|转述|发言|传话|说一句|说一下)|"
    r"(?:原话|转发|转自|摘自|转载|代发|引用|转述|台词|他说|她说|有人说)\s*[:：\n「“]|"
    r"^[「“\"『].+[」”\"』]$", re.S)
_TEMPLATE = re.compile(
    r"^(?:#接龙|【.{1,18}】.{0,30}(?:您好|通知|验证码)|(?:重要通知|特此声明|告警通知)\s*[:：])|"
    r"(?:邀请函|请柬|喜帖)\s*[:：]|良辰已定|(?:扫码|扫.{0,10}二维码|扫了?一?下).{0,100}进.{0,6}群|"
    r"复制.{0,8}打开.{0,15}(?:app|淘宝|拼多多)", re.S | re.I)


RESIDENCE = re.compile(r"(?:现居(?:住在|于)?|定居(?:在|于)?|居住在|住在|常住(?:在|地为)?)[：: ]*([一-龥]{2,18})")
HOME_STATEMENT = re.compile(r"(?:^|[，。！,!\s])(?:我|俺)(?:本人)?(?:现在|目前|一直|已经|长期)?(?:住在?|居住在|定居在?|现居|家在)([一-龥]{2,32})")

ATTRIBUTION = """区分发消息的人和文中说话的角色。模仿他人的台词、引用、代发、复制的第一人称段子和请柬都不能证明发送人或被模仿者的经历、身份和口头禅。
群聊中常见一本正经的反串、顺梗演戏、夸张口嗨、自黑装穷装富、阴阳怪气和反话正说，发言字面不等于事实真相，必须结合对话上下文、群友拆台/起哄反应与跨日行为一致性辨别真伪。
讨论某人不代表自称。结合前后文确认主语，拿不准就留空或说明不确定。坐标、收件地址、旅游和出差不能证明现居地，发帖时间也不是事件日期。禁止根据地址、工作地或活动地点猜测现居地，不能复述具体住址。"""


def attribution_warning(text):
    """明确的模仿、转帖和模板不能证明实际发送人或被模仿者的经历和习惯。"""
    text = text.strip()
    if _TEMPLATE.search(text) or re.fullmatch(r"https?://\S+", text, re.I):
        return "疑似模板、转帖或段子，不能据此确认本人情况"
    if _IMITATION.search(text):
        return "疑似模仿或转述，不能归为任何人的自述"
    for match in _ROLE.finditer(text):
        label = match[1]
        if label and label[-1].isdigit() and text[match.end():match.end()+1].isdigit():
            continue  # 例如「明天10:30出发」
        if not label or (label not in {"我", "我叫", "姓名", "我的名字", "我的姓名", "我的本名",
                                      "我性别", "我的性别", "本人性别",
                                      "时间", "地点", "地址", "备注", "原因", "结论", "问题", "建议", "总结",
                                      "正题", "我说", "我的名字是", "联系方式", "我寻思是这样"}
                         and not label.isdigit()):
            return "疑似替角色说话，冒号前的称呼不代表实际发言人"
    return None


class MentionIndex(NamedTuple):
    pattern: re.Pattern
    owners: dict
    # 仅在一次本群读取/预览内共用，禁止跨请求缓存旧归属。
    corpus: dict
    compact: dict


def mention_index(roster):
    owners = defaultdict(set)
    for sid, names in roster.items():
        for name in names:
            label = norm(name)
            if label and label not in {"所有人", "全体成员", "群成员", "everyone", "all"} and len(label) <= 48:
                owners[label].add(sid)
    # 即使长名有歧义也先匹配它，防止落到较短的另一个名字。
    compact = defaultdict(set)
    for name, people in owners.items():
        compact[re.sub(r"\s+", "", name)].update(people)
    pattern = "|".join(r"[^\S\r\n]*".join(map(re.escape, name))
                       for name in sorted(compact, key=len, reverse=True) if name) or "(?!)"
    return MentionIndex(re.compile("(?:" + pattern + ")" + _END), owners, {}, compact)


def _single(text, index):
    # 导出没有结构化 @ ID。优先按微信专用空格取全名，普通文本使用完整词边界。
    if text.count("@") != 1:
        return None
    before, _, tail = text.partition("@")
    if not tail or tail[0].isspace() or (before and re.search(r"[a-zA-Z0-9_.+-]$", before)):
        return None
    if "\u2005" in tail:
        label = tail.partition("\u2005")[0]
    elif match := index.pattern.match(norm(tail)):
        label = tail[:len(match[0])]
    else:
        return None
    owners = index.compact.get(re.sub(r"\s+", "", norm(label)))
    if owners and len(owners) == 1:
        return label, next(iter(owners))


def _target(text, index, sid):
    found = _single(text, index)
    return found[0] if found and found[1] == sid else None


def original(row, sid, index):
    text = row["content"]
    if row["type"] == 25 and row["reply_to"]:
        # ChatLab 的引用在第二段。引用内容可能是其他成员的发言或 @。
        text, sep, _ = text.partition("\n引用：")
        if not sep:
            return None
    elif row["type"] != 0 or row["reply_to"] is not None:
        return None
    if not 2 <= len(text) <= 600:
        return None
    if row["sender_id"] != sid and "@" not in text:
        return None
    if attribution_warning(text) or _INTRO.search(text.strip()) or _DISCLAIMER.search(text.strip()):
        return None
    result = dict(id=row["id"], timestamp=row["timestamp"], content=text)
    if row["sender_id"] != sid:
        label = _target(text, index, sid)
        if not label:
            return None
        sender = row["sender_name"]
        if sender == row["sender_id"] or re.search(r"wxid_|@chatroom", sender, re.I):
            sender = ""
        result.update(mention=label, sender_name=sender or "群友")
    return result


_INTRO = re.compile(
    r"(?:我(?:来|给你们?|给大家)?(?:模仿|学一?下|扮演|演一下)|(?:模仿|扮演)一下|"
    r"(?:我来)?(?:用|借).{1,12}(?:口气|语气|口吻)(?:说|讲|来)|以下是.{0,15}(?:原话|台词|转发))"
    r"[^。！？?\n]{0,18}$")
_DISCLAIMER = re.compile(r"^(?:这[句段个]?|上面|刚才|刚刚|我)?(?:是|在)?(?:模仿|学的|转发的|复制的|抄的|开玩笑的|段子|玩梗)")


def staged_ids(db, group_id, ids):
    """核对同一群同一发言人两分钟内的上下句，处理铺垫和澄清分开发的情况。"""
    if not ids:
        return set()

    def neighbor(op, order):
        return f"""(SELECT n.content FROM messages n
            WHERE n.account_id=m.account_id AND n.group_id=m.group_id AND n.sender_id=m.sender_id
              AND n.timestamp BETWEEN m.timestamp-120 AND m.timestamp+120
              AND (n.timestamp,n.position,n.id){op}(m.timestamp,m.position,m.id)
              AND n.type IN (0,25) AND n.content<>''
            ORDER BY n.timestamp {order},n.position {order},n.id {order} LIMIT 1)"""

    marks = ",".join("?" for _ in ids)
    rows = db.execute(f"""SELECT m.id,{neighbor('<', 'DESC')},{neighbor('>', 'ASC')}
        FROM messages m WHERE m.account_id='main' AND m.group_id=? AND m.id IN ({marks})""",
                      (group_id, *ids))
    return {mid for mid, before, after in rows
            if _INTRO.search((before or "").partition("\n引用：")[0].strip())
            or _DISCLAIMER.search((after or "").strip())}


def _spread(rows, limit):
    if limit <= 0:
        return []
    if len(rows) <= limit:
        return rows
    # 每段挑一条有内容的原文，超长文本不额外加分。
    edges = [i * len(rows) // limit for i in range(limit + 1)]
    return [max(rows[a:b], key=lambda r: (min(len(r["content"]), 60), r["timestamp"]))
            for a, b in zip(edges, edges[1:])]


# 这些模式只用于优先抽样和核对模型给出的原文，不从任意相邻短句自动建立称呼。
_GENERIC = set("""
大家 大家好 各位 兄弟 兄弟们 老哥 哥们 哥们儿 大哥 大佬 老板 大神 朋友 朋友们
哥俩 老铁 哥哥 姐姐 弟弟 妹妹 兄台 同学 同志 老师 帅哥 美女 宝贝 亲爱的
群主 管理员 群友 群成员 全体成员 所有人 家人们 你们 咱们 我们 自己 本人 对方 你好
谢谢 谢了 感谢 好的 哈哈 确实 是的 可以 没有 这个 那个 但是 所以 不是 就是 现在 今天
明天 昨天 怎么 什么 怎么了 在吗 为啥 为什么 真的 我觉得 那个谁 everyone all
""".split())
_SELF = re.compile(
    r'(?:^|[，。！,!\n])\s*(?:(?:以后|平时)?(?:大家|你们|群里|朋友们)?(?:都|可以|就|一般)?(?:叫我|喊我|称我为)|'
    r'(?:我|俺)(?:的)?(?:外号|绰号|昵称|小名)(?:是|叫|为|[:：])?)\s*[「“"]?'
    r'([\w·-]{2,16}?)(?:[」”"]|就行|就好|吧|啦)?(?:$|[，,。.!！\s])')
_CALL = re.compile(
    r"^(?:谢谢|多谢|请问|辛苦|麻烦)?([\w·-]{2,12}?)(?:[，,、！!？?~～\s]+|(?=你|您|在吗|来一下|咋了)|$)")


def usable_label(label):
    name = norm(label)
    return (2 <= len(name) <= 48 and sum(c.isalnum() for c in name) >= 2
            and name not in _GENERIC and not re.fullmatch(r"[啊哈呵嘿哦嗯哎啦嘻]+", name) and not name.isdecimal()
            and not re.search(r"wxid_|@|https?://|[\r\n]", name))


def self_label(text):
    if re.search(r"模仿|反串|转述|假装|转发|开玩笑|[他她]说", text):
        return None
    match = _SELF.search(text.strip())
    if (match and usable_label(match[1])
            and not re.match(r"帮|去|来|做|干|把|带|买|拿|找|给|发|看|吃|等|别|不要|起来", match[1])):
        return norm(match[1])


_FAMILY = {"哥哥", "姐姐", "弟弟", "妹妹", "大哥", "老哥", "兄弟"}


def kinship_reference(name, prefix):
    return name in _FAMILY and re.search(r"(?:[我你他她您咱](?:们?家)?的?|亲生?|堂|表)$", prefix)


def vocative(text, *, family=False):
    text = text.strip()
    match = _CALL.match(text)
    if not match or not (usable_label(match[1]) or family and match[1] in _FAMILY):
        return None
    tail = text[match.end():]
    if (re.search(r"模仿|反串|转述|转发|原话|[他她]说", text)
            or re.match(r"(?:[他她它]|说|的|是|又|好像|听说)", tail)
            or re.search(r"[你我他她它]|说|那个|这个", match[1])):
        return None
    return norm(match[1])


def address(row):
    """只取唯一 @ 名片后或引用互动开头的独立称呼，不切出长词的前缀。"""
    text = row["content"].strip()
    if "mention" in row:
        prefix = "@" + row["mention"]
        if not text.startswith(prefix):
            return None
        text = text[len(prefix):].lstrip(" \t\u2005，,")
    elif row.get("interaction") not in ("reply", "answered"):
        return None
    name = vocative(text, family=True)
    text = norm(text)
    if not name or not text.startswith(name):
        return None
    tail = text[len(name):].lstrip(" ,!?~")
    if not tail or tail.startswith(("你", "您", "在吗")):
        return name


def stable_calls(rows, authors):
    """独立 @ 后单独喊、异日另一人直接喊并有引用、第三条定向呼应，三条缺一不可。"""
    calls = defaultdict(list)
    for row in rows:
        if authors.get(row["id"]) not in (None, "", "UNKNOWN") and (name := address(row)):
            calls[name].append(row)
    for name, group in sorted(calls.items(), key=lambda pair: -len(pair[1])):
        if len(group) < 3:
            continue
        mentions = [r for r in group if "mention" in r and norm(r["content"]).endswith(name)]
        replies = [r for r in group if "interaction" in r and direct_call(r["content"])]
        for a in mentions:
            b = next((r for r in replies if _independent(a, r, authors)), None)
            if b:
                yield name, (a, b, next(r for r in group if r not in (a, b)))
                break


def _parts(text, label):
    return tuple(norm(t).strip(" ,.!?~、") for t in text.split("@" + label, 1))


def _corpus(db, group, index):
    """只按正文实际指向统计，每条只计一次，名片本身、引用卡片和多人 @ 都不计。"""
    if group not in index.corpus:
        items = []
        for row in db.execute("""SELECT content,sender_id FROM messages
                WHERE account_id='main' AND group_id=? AND type IN (0,25) AND instr(content,'@')>0""",
                              (group,)):
            text = row["content"].partition("\n引用：")[0]
            found = _single(text, index)
            if not found or row["sender_id"] in ("", "UNKNOWN", found[1]):
                continue
            label, target = found
            parts = _parts(text, label)
            called = address(dict(content=text, mention=label))
            if parts[0] and not parts[1]:
                called = parts[0]
            items.append((target, parts, called))
        index.corpus[group] = items
    return index.corpus[group]


def conflicting_addresses(db, group, sid, index, names, *, corroborated=()):
    """比较所有人的单人 @ 正文，第三人即使不在句首也计入冲突。"""
    items = _corpus(db, group, index)
    for name in names:
        counts = Counter(who for who, parts, _ in items if any(name in t for t in parts))
        others = sum(counts.values()) - counts[sid]
        # 已由双向互动独立印证的称呼允许一次顺带提及。单人 @ 新词要求至少 80% 指向同一成员。
        if (any(who != sid and called == name for who, _, called in items)
                or others >= 2 or (name not in corroborated and others * 4 > counts[sid])):
            yield name


_NOISE = re.compile(
    r"[你您我他她它咱谁这那哪啥么吗呢的了啊吧呀嘛说问叫喊]|"
    r"生日|快乐|恭喜|祝福|新年|节日|谢谢|辛苦|早安|晚安|早上|晚上|一起|怎么|是不是|"
    r"收到|知道|出来|赶紧|千万|先别|帮忙|麻烦|多谢|注意|再见|拜拜|加油|记得|安排|可以|欢迎|"
    r"^(?:是|在|去|来|到|给|让|帮|看|听|做|吃|带|等|找|发|买|请|有|能|要|想|不|别|还|真|祝|好|太|快|都|又|会|打|没|可|把)")
_TITLE = re.compile(r"^(?:[\u4e00-\u9fff]{1,2}?(?:老师|同学|师傅|老板|总|哥|姐|爷|别)|([\u4e00-\u9fff])\1)")
_CUE = re.compile(r"(?:^|[\s,!?。~、]|谢谢|辛苦|请问|麻烦|多谢)([\u4e00-\u9fff]{2,5}?)(?=$|[\s,!?。~、]|你|您|在吗)")
_INSIDE = re.compile(r"(?:谢谢|辛苦|请问|麻烦|多谢|拜托)([\u4e00-\u9fff]{2,5}?)(?=帮|能|来|给|把|辛苦|一下|啦|了|有空)")


def _terms(parts):
    """紧邻 @ 的呼语或正文中的独立呼语。无标点时限于叠字和带称谓的词。"""
    for side, text in enumerate(parts):
        for match in _CUE.finditer(text):
            yield match[1], match.start() == 0 or (side == 0 and match.end() == len(text))
        for match in _INSIDE.finditer(text):
            yield match[1], False
        if match := _TITLE.match(text):
            yield match[0], True


def _mention_pair(group, authors, sole):
    for a, b in combinations(group, 2):
        if (_independent(a, b, authors) or
                (a in sole and b in sole and authors[a["id"]] != authors[b["id"]]
                 and (a["timestamp"] + 28800) // 86400 != (b["timestamp"] + 28800) // 86400)):
            return a, b
    return None


def mention_calls(rows, authors, sid, index):
    """从待验证行中重建证据，不借未提交的其他原文替缺失行背书。"""
    calls, edges, solo = defaultdict(list), defaultdict(set), defaultdict(dict)
    answered = []
    for row in rows:
        author = authors.get(row["id"])
        if author in (None, "", "UNKNOWN", sid):
            continue
        if row.get("interaction") == "answered":
            answered.append(row)
        if "mention" not in row:
            continue
        parts = _parts(row["content"], row["mention"])
        if re.search("模仿|反串|转述|转发|原话|开玩笑", row["content"]):
            continue
        for name, edge in _terms(parts):
            if (not usable_label(name) or _NOISE.search(name) or index.owners.get(name, {sid}) != {sid}
                    or any(name + v in part for part in parts for v in ("说", "的", "让", "觉得"))):
                continue
            if row not in calls[name]:
                calls[name].append(row)
            if edge:
                edges[name].add(row["id"])
            if "".join(parts) == name:
                solo[name][author] = row
    for name, group in sorted(calls.items(), key=lambda item: -len(item[1])):
        if name in index.owners:
            continue
        group.sort(key=lambda r: r["id"] not in edges[name])
        # 同一天的接力呼叫必须有三个不同账号且除了 @ 与称呼没有其他正文。
        if len(solo[name]) >= 3:
            yield name, tuple(solo[name].values())[:3]
        elif len(edges[name]) >= 2 or len(group) >= 3:
            if pair := _mention_pair(group, authors, solo[name].values()):
                if not all(r["id"] in edges[name] for r in pair):
                    pair += (next(r for r in group if r not in pair),)
                yield name, pair
        elif len(name) == 2 and name[0] == name[1] and edges[name]:
            # 长词不能单独证明前缀也是外号。另需实际短叫法和本人回引，三条都留证。
            longer = next((r for word, hits in calls.items() if word.startswith(name) and word != name
                           for r in hits if r not in group and r["id"] in edges[word]), None)
            if not longer:
                continue
            for r in answered:
                text = norm(r["content"])
                if (text.startswith(name) and _TITLE.match(text)[0] == name
                        and not text.startswith((name + "的", name + "说"))
                        and _independent(group[0], r, authors)):
                    yield name, (group[0], r, longer)
                    break


def _interaction(row, anchor, sid, index):
    """引用优先。相邻消息只看前后各一条，不能借用回复其他人的消息。"""
    if not anchor or anchor["sender_id"] != sid or row["sender_id"] in ("", "UNKNOWN", sid):
        return None
    # 图片也有明确的原消息 ID 和发送账号。只认引用方向，不从图片推测正文。
    if anchor["type"] == 1:
        if not row["reply_to"]:
            return None
    elif not original(anchor, sid, index):
        return None
    item = original(row, row["sender_id"], index)
    if not item or "@" in item["content"] or re.search(r"模仿|反串|转述|转发|原话|开玩笑", item["content"]):
        return None

    def order(r):
        return r["timestamp"], r["position"], r["id"]

    if row["reply_to"]:
        if row["reply_to"] != anchor["message_id"] or order(row) <= order(anchor):
            return None
        kind = "reply"
    elif anchor["reply_to"] and anchor["reply_to"] == row["message_id"] and order(row) < order(anchor):
        kind = "answered"
    elif abs(row["timestamp"] - anchor["timestamp"]) <= 45:
        kind = "before" if order(row) < order(anchor) else "after"
    else:
        return None
    return dict(item, interaction=kind, anchor=anchor["id"])


def recheck(db, group, row, sid, index, raw):
    if "interaction" not in raw:
        return original(row, sid, index)
    aid = raw.get("anchor")
    if type(aid) is not int or not 0 < aid < 2**63:
        return None
    anchor = db.execute("""SELECT id,timestamp,position,message_id,content,sender_id,type,reply_to
        FROM messages WHERE account_id='main' AND group_id=? AND id=?""", (group, aid)).fetchone()
    item = _interaction(row, anchor, sid, index)
    if item and item["interaction"] in ("before", "after"):
        a, b = sorted((r["timestamp"], r["position"], r["id"]) for r in (row, anchor))
        if db.execute("""SELECT 1 FROM messages WHERE account_id='main' AND group_id=?
             AND (timestamp,position,id)>(?,?,?) AND (timestamp,position,id)<(?,?,?) LIMIT 1""",
                      (group, *a, *b)).fetchone():
            return None
    return item


# 只接受明确的第一人称陈述。“我是男生就去了”“我女的床”“我男人”都不能据此认人。
_GENDER = re.compile(
    r"^(?:先声明[，, ]*|其实|说清楚[，, ]*|别搞错了[，, ]*)?"
    r"(?:(?:我(?:本人)?|本人)(?:也|就|才|确实|本来)?是(?:一?个|一位)?|"
    r"(?:我的?|本人)性别(?:是|为|[：:])?|本人|我(?=[男女]的)|(?:只有|就)?我一个|我作为一(?:个|名))"
    r"\s*([男女])(?:的|生|性|士|孩子?|人)?(?:啊|呀|哦|呢|哈|啦|哟|嘛)?[。！!~～\s]*$"
)


def gender_statement(row):
    if row.get("mention") or row.get("interaction"):
        return None
    match = _GENDER.fullmatch(row["content"].strip())
    return match[1] if match else None


def gender_evidence(db, group, index):
    """单群扫描明确自述，避免时段抽样遗漏或只取到矛盾说法中的一条。只在当前请求内复用。"""
    key = ("gender", group)
    if key not in index.corpus:
        found = defaultdict(list)
        rows = db.execute("""
            SELECT id,timestamp,content,sender_id,type,reply_to FROM messages
            WHERE account_id='main' AND group_id=? AND type IN (0,25)
              AND (instr(content,'男')>0 OR instr(content,'女')>0)
              AND (instr(content,'我')>0 OR instr(content,'本人')>0)
            ORDER BY timestamp DESC,id DESC
        """, (group,))
        for row in rows:
            sid = row["sender_id"]
            item = original(row, sid, index)
            if item and gender_statement(item):
                found[sid].append(item)
        ids = [r["id"] for items in found.values() for r in items]
        excluded = set()
        for i in range(0, len(ids), 400):
            excluded.update(staged_ids(db, group, ids[i:i+400]))
        verified = {}
        for sid, items in found.items():
            refs = [r for r in items if r["id"] not in excluded]
            values = {gender_statement(r) for r in refs}
            if len(values) == 1:
                verified[sid] = (values.pop(), refs[:4])
        index.corpus[key] = verified
    return index.corpus[key]


def _interactions(db, group, sid, index, anchors):
    # 在完整时间线上定位邻居，不能先过滤掉其他人、图片或系统消息。
    rows = db.execute("""
        WITH timeline AS (
            SELECT id,sender_id,lag(id) OVER w AS prev_id,lead(id) OVER w AS next_id
            FROM messages WHERE account_id='main' AND group_id=?
            WINDOW w AS (ORDER BY timestamp,position,id)
        ), links AS (
            SELECT id AS anchor,prev_id AS other,1 AS priority FROM timeline WHERE sender_id=?
            UNION ALL SELECT id,next_id,1 FROM timeline WHERE sender_id=?
            UNION ALL SELECT a.id,r.id,0 FROM messages a JOIN messages r
              ON a.account_id=r.account_id AND a.group_id=r.group_id AND a.message_id=r.reply_to
              WHERE a.account_id='main' AND a.group_id=? AND a.sender_id=? AND r.type=25
            UNION ALL SELECT a.id,r.id,0 FROM messages a JOIN messages r
              ON a.account_id=r.account_id AND a.group_id=r.group_id AND a.reply_to=r.message_id
              WHERE a.account_id='main' AND a.group_id=? AND a.sender_id=? AND a.type=25
        )
        SELECT m.id,m.timestamp,m.position,m.content,m.sender_id,m.type,m.reply_to,m.message_id,l.anchor
        FROM links l JOIN messages m ON m.id=l.other
        WHERE m.type IN (0,25) AND m.sender_id<>? AND length(m.content)>=2
        ORDER BY m.timestamp,m.position,m.id,l.priority,l.anchor
    """, (group, sid, sid, group, sid, group, sid, sid))
    seen = set()
    for row in rows:
        if row["id"] in seen or row["anchor"] not in anchors:
            continue
        item = _interaction(row, anchors[row["anchor"]], sid, index)
        if item:
            seen.add(row["id"])
            yield item, row["sender_id"]


def _paired_calls(pool, authors):
    calls = defaultdict(list)
    for row in pool:
        name = vocative(row["content"])
        if name:
            calls[name].append(row)
    for rows in sorted(calls.values(), key=len, reverse=True):
        pair = independent_pair(rows, authors)
        if pair:
            yield from pair


def direct_call(text):
    return re.search(r"你|您|在吗|请问|谢谢|麻烦|多谢|辛苦|咋了|来一下", text)


def _independent(a, b, authors):
    return (authors[a["id"]] != authors[b["id"]]
            and (a["timestamp"] + 28800) // 86400 != (b["timestamp"] + 28800) // 86400
            and norm(a["content"]) != norm(b["content"]))


def independent_pair(rows, authors):
    for a in rows:
        if a.get("interaction") != "reply" or not direct_call(a["content"]):
            continue
        for b in rows:
            if _independent(a, b, authors):
                return a, b


def samples(db, group_id, sid, index, *, interactions=True, additional=None):
    from .storage import map_local
    map_local(db)
    rows = db.execute("""
        SELECT id,timestamp,content,sender_id,sender_name,type,reply_to,message_id,position
        FROM messages WHERE account_id='main' AND group_id=? AND type IN (0,1,25)
        AND (sender_id=? OR instr(content,'@')>0) ORDER BY timestamp,position,id
    """, (group_id, sid))
    sent, received, replies, seen = [], {}, {}, set()
    anchors, authors = {}, {}
    for raw in rows:
        if interactions and raw["sender_id"] == sid:
            anchors[raw["id"]] = raw
        item = original(raw, sid, index)
        if not item:
            continue
        key = (raw["sender_id"], item["content"].strip())
        if key in seen:
            continue
        seen.add(key)
        if "mention" in item:
            received[raw["message_id"]] = item
            authors[item["id"]] = raw["sender_id"]
        else:
            sent.append(item)
            if raw["reply_to"]:
                replies[raw["reply_to"]] = item

    paired = [mid for mid in received if mid in replies]
    incoming = list(received.values())
    selected = {}

    def add(pool, limit, cue=None):
        choices = [r for r in pool if r["id"] not in selected and (not cue or cue.search(r["content"]))]
        for row in _spread(choices, limit):
            selected[row["id"]] = row

    pool = []
    if anchors:
        for item, author in _interactions(db, group_id, sid, index, anchors):
            key = author, item["content"].strip()
            if key not in seen:
                seen.add(key)
                pool.append(item)
                authors[item["id"]] = author
    # 给直接回复、紧邻互动和 @ 分别留位置。多人呼应的两条证据成对入选。
    for _, proof in stable_calls(incoming + pool, authors):
        add(proof, 3)
        if len(selected) >= 12:
            break
    # 先选统计证据再抽普通 @。同一称呼的依据必须一起留在 64 条上限内。
    for _, proof in mention_calls(incoming + pool, authors, sid, index):
        if len(selected) + len(proof) > 24:
            break
        add(proof, len(proof))
    pairs = list(_paired_calls(pool, authors))
    add(pairs[:12], 12)
    for kind, quota in (("reply", 12), ("answered", 4), ("before", 6), ("after", 6)):
        subset = [r for r in pool if r["interaction"] == kind]
        calls = [r for r in subset if vocative(r["content"])]
        start = len(selected)
        add(calls, quota // 2)
        add(subset, quota - (len(selected) - start))
    extra = list(selected.values())
    selected.clear()
    add([r for r in sent if self_label(r["content"])], 8)
    add(sent, 16, _IDENTITY)
    add(sent, 36, _LIFE)
    add(sent, 32, _HOBBY)
    for r in extra:
        if "anchor" not in r:
            continue
        anchor = anchors[r["anchor"]]
        if anchor["type"] != 1:
            selected[anchor["id"]] = original(anchor, sid, index)
    add([replies[mid] for mid in paired], min(12, 160 - len(selected)))
    add(sent, 160 - len(selected))
    own_count = len(selected)
    add(extra, len(extra))
    add([received[mid] for mid in paired if replies[mid]["id"] in selected], min(12, 64 - len(extra)))
    for cue, limit in ((_IDENTITY, 10), (_LIFE, 16), (_HOBBY, 12)):
        add(incoming, min(limit, 64 - (len(selected) - own_count)), cue)
    add(incoming, 64 - (len(selected) - own_count))
    if additional is not None:
        # 保留原来的称呼/身份抽样。另从未入选的本人发言中按时间段取生活、爱好、态度与互动。
        base = set(selected)
        add(sent, 80, _LIFE)
        add(sent, 80, _HOBBY)
        add(sent, 96, _ATTITUDE)
        add(sent, 320 - (len(selected) - len(base)))
    staged = staged_ids(db, group_id, selected)
    if additional is not None:
        for mid in selected.keys() - base:
            row = selected.pop(mid)
            if mid not in staged:
                additional[str(mid)] = row
    ordered = sorted(selected.values(), key=lambda r: (r["timestamp"], r["id"]))
    return {str(r["id"]): r for r in ordered if r["id"] not in staged and r.get("anchor") not in staged}


def _clean_ctx(text, limit=68):
    body = (text or "").partition("\n引用：")[0].strip()
    body = re.sub(r"\s+", " ", body)
    if not body or re.search(r"wxid_|@chatroom", body, re.I):
        return ""
    return body[:limit] + ("…" if len(body) > limit else "")


def sample_contexts(db, group_id, ids, sid, *, window=180):
    """为本人样本补齐同群对话上下文（被引用原话、紧邻前文、后续及群友直接回复），用于识别反串、玩笑与言行反差。"""
    target_ids = sorted({int(i) for i in ids if type(i) is int or (isinstance(i, str) and i.isdigit())})
    if not target_ids:
        return {}
    meta = {}
    for start in range(0, len(target_ids), 400):
        chunk = target_ids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        rows = db.execute(f"""
            WITH timeline AS (
                SELECT id, timestamp, position, message_id, reply_to,
                       lag(id) OVER w AS prev_id,
                       lead(id) OVER w AS next_id,
                       lead(id, 2) OVER w AS next2_id
                FROM messages
                WHERE account_id='main' AND group_id=? AND type IN (0, 25) AND content<>''
                WINDOW w AS (ORDER BY timestamp, position, id)
            )
            SELECT id, timestamp, message_id, reply_to, prev_id, next_id, next2_id
            FROM timeline
            WHERE id IN ({marks})
        """, (group_id, *chunk))
        for r in rows:
            meta[r["id"]] = r
    if not meta:
        return {}

    neighbor_ids = sorted({
        nid for r in meta.values()
        for nid in (r["prev_id"], r["next_id"], r["next2_id"]) if nid
    })
    by_id = {}
    for start in range(0, len(neighbor_ids), 400):
        chunk = neighbor_ids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        for r in db.execute(f"""
            SELECT id, timestamp, sender_id, content, message_id
            FROM messages WHERE account_id='main' AND group_id=? AND id IN ({marks})
        """, (group_id, *chunk)):
            by_id[r["id"]] = r

    parent_mids = sorted({r["reply_to"] for r in meta.values() if r["reply_to"]})
    by_mid = {}
    for start in range(0, len(parent_mids), 400):
        chunk = parent_mids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        for r in db.execute(f"""
            SELECT message_id, id, timestamp, sender_id, content
            FROM messages WHERE account_id='main' AND group_id=? AND type IN (0, 25) AND message_id IN ({marks})
        """, (group_id, *chunk)):
            by_mid[r["message_id"]] = r

    own_mids = sorted({r["message_id"] for r in meta.values() if r["message_id"]})
    direct_replies = defaultdict(list)
    for start in range(0, len(own_mids), 400):
        chunk = own_mids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        for r in db.execute(f"""
            SELECT reply_to, id, timestamp, sender_id, content
            FROM messages WHERE account_id='main' AND group_id=? AND type IN (0, 25) AND reply_to IN ({marks})
            ORDER BY timestamp, position, id
        """, (group_id, *chunk)):
            if len(direct_replies[r["reply_to"]]) < 3:
                direct_replies[r["reply_to"]].append(r)

    contexts = {}
    for mid, info in meta.items():
        ts = info["timestamp"]
        parts, seen_ids = [], {mid}
        parent = by_mid.get(info["reply_to"]) if info["reply_to"] else None
        if parent and parent["id"] not in seen_ids:
            snippet = _clean_ctx(parent["content"])
            if snippet:
                role = "回复本人前文" if parent["sender_id"] == sid else "回复群友"
                parts.append(f"{role}「{snippet}」")
                seen_ids.add(parent["id"])

        prev_row = by_id.get(info["prev_id"]) if info["prev_id"] else None
        if prev_row and prev_row["id"] not in seen_ids and 0 <= ts - prev_row["timestamp"] <= window:
            snippet = _clean_ctx(prev_row["content"], 60)
            if snippet:
                role = "本人前句" if prev_row["sender_id"] == sid else "前文群友"
                parts.append(f"{role}「{snippet}」")
                seen_ids.add(prev_row["id"])

        follow = []
        for r in direct_replies.get(info["message_id"], ()):
            if r["id"] not in seen_ids:
                follow.append(r)
                seen_ids.add(r["id"])
        for nid in (info["next_id"], info["next2_id"]):
            nrow = by_id.get(nid) if nid else None
            if nrow and nrow["id"] not in seen_ids and 0 <= nrow["timestamp"] - ts <= window:
                follow.append(nrow)
                seen_ids.add(nrow["id"])

        follow_parts = []
        for r in follow[:2]:
            snippet = _clean_ctx(r["content"], 64)
            if snippet:
                role = "本人后续" if r["sender_id"] == sid else "群友回应"
                follow_parts.append(f"{role}「{snippet}」")
        if follow_parts:
            parts.append("；".join(follow_parts))

        if parts:
            ctx = "｜".join(parts)
            contexts[mid] = ctx[:230] + ("…" if len(ctx) > 230 else "")
    return contexts


def style_summary(rows):
    """基于本人发言样本计算轻量化表达节奏统计，帮助模型把握整体基线。"""
    if not rows:
        return {}
    lengths = [len(r["content"].strip()) for r in rows]
    stamps = [r["timestamp"] for r in rows]
    day_set = {(t + 28800) // 86400 for t in stamps}
    import time as _time
    start = _time.strftime("%Y-%m-%d", _time.gmtime(min(stamps) + 28800))
    end = _time.strftime("%Y-%m-%d", _time.gmtime(max(stamps) + 28800))
    short_ratio = round(sum(n <= 18 for n in lengths) * 100 / len(lengths))
    long_count = sum(n >= 60 for n in lengths)
    return {
        "样本条数": len(rows),
        "覆盖天数": len(day_set),
        "时间范围": f"{start} 至 {end}",
        "平均字数": round(sum(lengths) / len(lengths), 1),
        "短句占比": f"{short_ratio}%",
        "长发言条数": long_count,
    }
