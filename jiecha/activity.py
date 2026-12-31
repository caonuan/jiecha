"""仅对当前群已归属的主号原始消息做确定性统计，不从检索样本估算。"""
from __future__ import annotations

import re
from datetime import datetime, timezone, timedelta

_ZONE = timezone(timedelta(hours=8))
_STATS = re.compile(r"发言量|活跃度|发言次数|发言.{0,5}(?:排名|第几|最多|多少|几条|最少)|话[多少]|"
                    r"(?:说话|聊天|消息|表情包?|发了).{0,6}(?:占比|比例|几条|多少|排名|最多|最少)|"
                    r"谁.{0,5}(?:最活跃|最爱说话|发言|话最多|说话最多)|(?:发|说)了?多少条")
_ANALYSE = re.compile(r"画像|分析|剖析|评价|介绍|说话风格|活跃|表情包")
_CALENDAR = re.compile(
    r"(?<!\d)(?:(?:(\d{4})年)?(\d{1,2})月)?(\d{1,2})([日号])"
    r"((?:[^，,。！?？\n\d]{0,8}(?:生日|聚会|放假|活动))?[，, ]?(?:正好|刚好|恰好|碰巧)?(?:是|在)?[（(]?)"
    r"(?:下下|下|本|这)?(?:周|星期|礼拜)[一二三四五六日天末]")


_QUOTE_SPAN = re.compile(r"[「“『\"][^」”』\"\n]{1,300}[」”』\"]")


def word_frequency(question):
    return bool(re.search("词频|提过|提到|出现过|出现了|说过.{0,8}[字词]|关键词",question)
                and re.search("次数|多少次|几次|总数|词频|多少遍",question))


def calendar(text, now):
    quoted = [m.span() for m in _QUOTE_SPAN.finditer(text)]

    def explicit(m):
        # 原话引文内的历史日期保持原样，不按当前年份改写。
        if any(a <= m.start() and m.end() <= b for a, b in quoted):
            return m[0]
        year, month, day, suffix, between = m.groups()
        base_year = datetime.fromtimestamp(now, _ZONE).year
        if not month:
            # 只在同句、同月并列日期里继承年份和月份。
            prev = re.search(r"(?:(\d{4})年)?(\d{1,2})月\d{1,2}[日号][^。！\n\d]{0,18}$", text[:m.start()])
            if not prev:
                return m[0]
            year, month = prev.groups()
        rel_year = False
        if not year and re.search(r"明年\s*$", text[:m.start()]):
            year, rel_year = base_year + 1, True
        elif not year and re.search(r"去年\s*$", text[:m.start()]):
            year, rel_year = base_year - 1, True
        elif not year and month == "1":
            previous = re.search(r"(?:(\d{4})年)?12月\d{1,2}[日号][^。！？\n\d]{0,18}$", text[:m.start()])
            if previous:
                year = int(previous[1] or base_year) + 1
        try:
            date = datetime(int(year or base_year), int(month), int(day))
        except ValueError:
            return m[0]
        prefix = "" if rel_year else f"{date.year}年"
        return f"{prefix}{date.month}月{date.day}{suffix}{between}周{'一二三四五六日'[date.weekday()]}"
    return _CALENDAR.sub(explicit, text)


def calendar_query(text, now):
    """仅返回能直接计算的日期，不按聊天句式预先编写答复。"""
    part = r"(?:\d{4}年|今年|明年|去年|后年)?\d{1,2}月\d{1,2}[日号]"
    match = re.fullmatch(
        rf"(?:请问|帮我查一下)?({part}(?:[和、及]{part}){{0,5}})(?:元旦)?(?:分别)?(?:是)?(?:周|星期|礼拜)几[呀啊呢？?。]*",
        text,
    )
    if not match:
        return
    current = year = datetime.fromtimestamp(now, _ZONE).year
    result = []
    for token in re.split("[和、及]", match[1]):
        m = re.fullmatch(r"(?:(\d{4})年|(今年|明年|去年|后年))?(\d{1,2})月(\d{1,2})[日号]", token)
        if m[1]:
            year = int(m[1])
        elif m[2]:
            year = current + {"今年": 0, "明年": 1, "去年": -1, "后年": 2}[m[2]]
        try:
            day = datetime(year, int(m[3]), int(m[4]))
        except ValueError:
            return "这个日期不存在，再看下月份和日子。"
        result.append(f"{year}年{day.month}月{day.day}日是周{'一二三四五六日'[day.weekday()]}")
    return "，".join(result) + "。"


def needed(question, targets):
    return bool(_STATS.search(question) or (targets and _ANALYSE.search(question)))


def compute(db, group, directory, targets, now, window):
    if directory.group != group or any(t.group != group for t in targets):
        raise PermissionError
    since, end = window or (0, int(now)+1)
    # UNKNOWN 是副号增量占位，不能当成一个人参加排名。message_id 已在主号归档唯一去重。
    rows = db.execute("""
        SELECT m.sender_id,count(*) AS amount,
               count(*) FILTER (WHERE m.type=0) AS texts,
               count(*) FILTER (WHERE m.content='[动画表情]') AS stickers,
               min(m.timestamp),max(m.timestamp)
        FROM messages m JOIN groups g USING(account_id,group_id)
        WHERE m.account_id='main' AND m.group_id=? AND g.kind='group'
          AND m.timestamp>=? AND m.timestamp<? AND m.sender_id<>'UNKNOWN'
        GROUP BY m.sender_id ORDER BY amount DESC,m.sender_id
    """, (group, since, min(end, int(now)+1))).fetchall()
    requested = {t.person for t in targets}
    members = []
    last, rank = None, 0
    for i, (sid, total, texts, stickers, first, final) in enumerate(rows, 1):
        if total != last:
            rank, last = i, total
        info = directory.roster.get(sid)
        if not info or (requested and info["person_id"] not in requested):
            continue
        name = directory.preferred.get(sid) or info["name"]
        if name not in directory.names[sid]:
            continue
        members.append(dict(称呼=name, 消息数=total, 文字消息条数=texts, 发言排名=rank, 动画表情数=stickers,
                            动画表情占比=f"{stickers/total:.1%}",
                            首条=datetime.fromtimestamp(first, _ZONE).date().isoformat(),
                            末条=datetime.fromtimestamp(final, _ZONE).date().isoformat()))
    return dict(范围="本群已归属账号的主号归档，未对账的副号记录不参与", 发送账号数=len(rows),
                消息总数=sum(row[1] for row in rows), 成员=members[:60])


def direct(question, data, targets):
    """明确问一个人的发言量或表情占比，直接使用聚合结果。"""
    if len(targets) != 1 or len(data["成员"]) != 1:
        return
    name = re.escape(targets[0].display)
    # 同一个人、同一时段的多个统计量来自同一行，避免让模型重算。整句都须是这些量。
    metric = (r"(?:发了(?:多少|几)条消息|发言量(?:是多少|多少)?|发言(?:量)?排(?:名)?第几|"
              r"(?:的)?(?:动画)?表情包?占比(?:是多少|多少)?)(?:啊|呢|呀)?")
    if not re.fullmatch(rf"(?:那|请问|看看|查一下)?(?:我|{name})(?:今天|昨天|前天|本月|本周|上周|上月)?(?:在群里)?(?:一共|总共)?"
                        rf"{metric}(?:[、，,？?和及]\s*{metric}){{0,2}}[？?。！!]*", question):
        return
    r = data["成员"][0]
    return (f'按群里已归档的记录，{r["称呼"]}发了{r["消息数"]}条，排第{r["发言排名"]}。'
            f'其中动画表情{r["动画表情数"]}条，占{r["动画表情占比"]}。')


def fields(row):
    """只呈现本群实际可核对的统计。没有原话时不让模型从统计推断人际关系或性格。"""
    keys = ("称呼","消息数","发言排名","动画表情占比")
    return " · ".join(str(row[key]) if key=="称呼" else key+" "+str(row[key]) for key in keys)


def verify(answer, stats, *, include_totals=False):
    """拦截与发言量、表情比例明显相反的概括。数字直接来自本轮聚合。"""
    if not stats or len(stats["成员"]) != 1:
        return answer
    row = stats["成员"][0]
    rank, count = row["发言排名"], stats["发送账号数"]
    share = row["动画表情数"] / row["消息数"]
    issues = [r"(?:文字|文本).{0,10}[一二三四五六七八九十百千万\d]多?个?字"]
    if count >= 5 and rank <= max(2, count // 4):
        issues.append(r"话(?:很?少|不多|比较少|偏少)|少言寡语|发言(?:量)?(?:很少|少|不多)|很少(?:发言|接话|说话)|不常发言|不爱说话")
    if share < .5:
        issues.append(r"(?:表情.{0,10}(?:一大半|过半|一半以上|占大头)|(?:一大半|过半|一半以上|大部分).{0,10}表情)")
    def invalid(line):
        if any(re.search(p, line) for p in issues):
            return True
        if any(int(v) != rank for v in re.findall(r"(?:发言|消息|活跃度).{0,10}排(?:名)?第(\d+)", line)):
            return True
        if any(int(v.replace(",", "")) != row["消息数"] for m in re.finditer(
                r"(?:消息数是?|发了)(\d[\d,]*)条(?:消息|发言)?", line)
               for v in (m[1],)
               if not re.search(r"(?:今天|昨天|前天|昨晚|刚才|刚刚|最近|这几天|本周|这周|上周|本月|这月|这段时间|样本里|只看到|抽样|其中|文字|动画表情)[^。！？\n]{0,16}$",
                                line[:m.start()])):
            return True
        return any(abs(float(v) - share*100) > .51 for v in re.findall(r"表情[^。！\n\d]{0,12}(\d{1,3}(?:\.\d+)?)%", line))
    lines = re.split(r"(?<=[。！？\n])", answer)
    if not any(invalid(line) for line in lines):
        if (include_totals and str(row["消息数"]) not in answer.replace(",", "")
                and row["动画表情占比"] not in answer):
            # 核验可能删掉整句，保留独立可核对的统计字段，不让模型再猜措辞或数字。
            return fields(row) + "\n" + answer
        return answer
    detail = (f'{row["称呼"]}在已归档的记录里发了{row["消息数"]}条，排第{rank}，'
              f'其中动画表情占{row["动画表情占比"]}。')
    valid = "".join(line for line in lines if not invalid(line)).strip()
    # 草稿的其他句子已经给出准确总量时，不再拼一份相同的统计。
    if str(row["消息数"]) in valid.replace(",", "") and row["动画表情占比"] in valid:
        return valid
    return detail + valid
