"""人物事实归属。按分句绑定本人原话，不能由整段画像或助手旧答背书。"""
from __future__ import annotations

import re

from .profile_samples import attribution_warning, norm

FAMILY = re.compile(r"老公|老婆|丈夫|妻子|配偶|伴侣|对象|男朋友|女朋友|男友|女友|儿子|女儿|小孩|孩子|已婚|结婚|育有")
JOB = re.compile(r"前端|后端|全栈|程序员|工程师|从事|任职|职业|出身|开发人员|就职|毕业于|离职|实习|岗位|工作|程序猿|学历")
_ROLE_JOB = re.compile(r"前端|后端|全栈|程序员|工程师|出身|开发人员|就职|毕业于|离职|实习|程序猿|学历|任职")
_JOB_SIGNALS = {
    "前端": re.compile(r"前端|CSS|HTML|Vue|React|页面样式|交互设计|Figma|JavaScript|TypeScript|组件", re.I),
    "后端": re.compile(r"后端|Go|Java|Python|接口|数据库|SQL|Nginx|部署|服务器|运维|QPS|索引|日志", re.I),
    "全栈": re.compile(r"全栈|(?:前端|CSS|页面).*(?:后端|接口|部署)|(?:后端|接口|部署).*(?:前端|CSS|页面)", re.I),
    "程序员": re.compile(r"程序员|代码|接口|bug|部署|日志|堆栈|提测|CSS|SQL|Go|Python|Java|Linux", re.I),
    "工程师": re.compile(r"工程师|代码|接口|bug|部署|日志|堆栈|提测|CSS|SQL|Go|Python|Java|Linux|架构|运维", re.I),
    "开发人员": re.compile(r"开发人员|代码|接口|bug|部署|日志|提测|CSS|SQL|Go|Python|Java", re.I),
    "程序猿": re.compile(r"程序猿|代码|接口|bug|部署|日志|提测|CSS|SQL|Go|Python|Java", re.I),
}
_ASSERT_FAMILY = re.compile(
    r"已婚|育有|(?:刚|已经|去年|今年)?结婚|"
    r"(?:有|带|和|跟)(?:一|两|二|三|\d|个|名|位)?(?:老公|老婆|丈夫|妻子|配偶|伴侣|对象|男朋友|女朋友|男友|女友|儿子|女儿|小孩|孩子)|"
    r"(?:老公|老婆|丈夫|妻子|配偶|伴侣|对象|男朋友|女朋友|男友|女友|儿子|女儿|小孩|孩子)(?:是|叫|在|做|买|带)"
)
_ASSERT_JOB = re.compile(
    r"(?:前端|后端|全栈|程序员|工程师|开发人员|程序猿)(?:出身|开发|岗|工作)?|"
    r"(?:从事|任职于?|就职于?|毕业于|实习于?|离职|学历)"
)
_NON_LITERAL_FRAMING = re.compile(r"反串|调侃|自黑|玩梗|开玩笑|反话|反讽|戏谑|口嗨|演|装|假装|人设|吐槽|讨论|话题|职场|压力|节奏|方式|风格|习惯|像")
_HEARSAY = re.compile(r"招聘|岗位|招人|有坑|听说|据说|貌似|假如|要是|如果|开玩笑|玩梗|剧本|扮演|台词|引用：|\nQuote |[他她]说[过了]?[“「]|[?？]")
_PRIVATE = re.compile(r"性取向|同性恋|异性恋|双性恋|是[个名]?gay|是[个名]?拉拉", re.I)
_UNRELIABLE = re.compile(r"游戏|虚构世界|剧本|扮演|台词|假如|要是|如果|开玩笑|玩梗|听说|貌似|据说|招聘|岗位|招人|有坑|[?？]|(?:不是|没有|不做|并非|不再|没做过)")
_OWN = re.compile(r"(?:^|[\s，。！,;；])(?:周末|昨天|今天|之前|以前|现在|最近)?(?:我|俺|本人)")
_CORRECT = re.compile(r"不是|不做|没有|并非|从没|没做过|不对|搞错|弄错|不再|错了|别乱说|瞎说")
_PARTS = re.compile(r"[^，,。！？!?；;\n]+[，,。！？!?；;\n]*")


def parts(value):
    return _PARTS.findall(value)


def personal_text(text):
    return (bool(_OWN.search(text)) and not _UNRELIABLE.search(text)
            and not attribution_warning(text) and not re.search(r"引用：|\nQuote |[他她]说[过了]?[“「]", text))


def support(part, rows, *, background=False, synthesized=False):
    """返回支撑该分句的原文行。None 表示口吻等非事实描述，仍由原字段检查。"""
    if _PRIVATE.search(part) or re.search(r"收件|收货|地址|门牌|车牌|电话|身份证|\d{7,}", part):
        return []
    if synthesized and background:
        # 跨日多条自述综合出的基本情况：放行合理概括（兼容中文省略「我」的日常自述），
        # 但仍严守家庭/具体职业角色与本人更正红线。
        fam_tags = set(FAMILY.findall(part))
        job_tags = set(_ROLE_JOB.findall(part))
        ordered = [r for r in sorted(rows, key=lambda r: r.get("timestamp", 0))
                   if not (r.get("mention") or r.get("interaction") or r.get("assistant") or r.get("kind"))]
        valid_rows = [r for r in ordered
                      if not attribution_warning(r["content"]) and not _HEARSAY.search(r["content"])]
        if not (fam_tags or job_tags):
            return valid_rows
        by_tag = {t: [] for t in (fam_tags | job_tags)}
        for row in ordered:
            text = row["content"]
            for t in fam_tags:
                if t in text:
                    if _CORRECT.search(text):
                        by_tag[t].clear()
                    elif personal_text(text):
                        by_tag[t].append(row)
            for t in job_tags:
                if t in text and _CORRECT.search(text):
                    by_tag[t].clear()
                elif not attribution_warning(text) and not _HEARSAY.search(text):
                    sig = _JOB_SIGNALS.get(t)
                    if t in text or (sig and sig.search(text)):
                        by_tag[t].append(row)
        if all(by_tag.values()):
            seen = {}
            for hits in by_tag.values():
                for r in hits:
                    seen[r.get("id", id(r))] = r
            return list(seen.values())
        return []
    if not background:
        # 非基本情况字段（性格/兴趣/风格）允许谈及工作、职场或描述反串玩笑，仅拦截未经证实的真实身份断言。
        if _NON_LITERAL_FRAMING.search(part):
            return None
        if not (_ASSERT_FAMILY.search(part) or _ASSERT_JOB.search(part)):
            return None
    tags = set(FAMILY.findall(part) + JOB.findall(part))
    if not tags and not background:
        return None
    phrase = norm(part).strip("，,。！？!?；;、. ")
    if not phrase:
        return []
    result = []
    for row in sorted(rows, key=lambda r: r.get("timestamp", 0)):
        if row.get("mention") or row.get("interaction") or row.get("assistant") or row.get("kind"):
            continue
        text = row["content"]
        if tags and _CORRECT.search(text) and any(t in text for t in tags):
            result.clear()
        if not tags and not attribution_warning(text) and not _UNRELIABLE.search(text):
            # 普通兴趣和活动允许改写，但同一条本人原文要覆盖主要实词，不能凑多条无关证据。
            topic = re.sub(r"^(?:曾经?|经常|多次)?(?:提到|提及|关注|喜欢|爱好|参与|讨论|分享|聊过|热爱|自述|擅长|对)", "", phrase)
            words = {topic[i:i+2] for i in range(len(topic)-1) if topic[i:i+2].isalnum()}
            overlap = sum(w in norm(text) for w in words)
            if words and overlap >= max(min(2, len(words)), len(words)*.55) and not _CORRECT.search(text):
                result.append(row)
                continue
        if not personal_text(text):
            continue
        if any(t not in text for t in tags):
            continue
        # 仅允许抽取式背景，不能把群友问话或同一条消息中另一人的经历拼进来。
        snippet = re.sub(r"^(?:本人|我|俺)(?:的)?", "", phrase)
        for clause in parts(text):
            if not _OWN.match(clause.strip()):
                continue
            clean = norm(clause)
            if not snippet or len(snippet) < 2:
                continue
            if snippet in clean or (snippet.startswith("住在") and snippet[2:]
                                    and "我家在" + snippet[2:] in clean):
                if not tags or re.match(r"^(?:我|俺|本人)(?:的|家|是|在|有|做|以前|曾经|之前|现在|目前|已经|刚|一直|当过|当|负责|从事|们|个|一|名|位)*"
                                        + re.escape(snippet), clean):
                    result.append(row)
                    break
    return result


def ground(value, rows, *, background=False, synthesized=False):
    kept = []
    for sentence in re.split(r"(?<=[。！？!?；;\n])", value):
        clauses = parts(sentence)
        for part in clauses:
            if support(part, rows, background=background, synthesized=synthesized) != []:
                kept.append(part)
            elif kept and kept[-1].endswith(("，", ",")):
                kept[-1] = kept[-1][:-1] + "。"
    return "".join(kept)


def claims(value, rows):
    """仅供本群复核。行号由数据库复查后的原文提供。"""
    for part in parts(value):
        matches = support(part, rows, background=True)
        if matches:
            yield dict(内容=part, 依据=[r["id"] for r in matches],
                       最后发言时间=max(r["timestamp"] for r in matches))


def relationship_question(text):
    return (FAMILY.search(text) and not re.search(r"游戏|脑筋急转弯|谜语|假如|如果|段子", text)
            and re.search(r"是谁|是哪个|是哪位|叫什么|有(?:个|了)?(?:女儿|儿子|孩子|小孩)|(?:老公|老婆|丈夫|妻子|男友|女友)是", text))


def relation(text, focus, rows, directory):
    """对明确的‘某人的伴侣是谁’只接受该人直接说出的同向关系和唯一对象。"""
    if len(focus) == 1:
        person = focus[0]
        term = FAMILY.search(text)[0]
        resolved = set()
        for row in sorted(rows, key=lambda r: r.get("timestamp") or 0):
            if row.get("kind") or row.get("assistant") or row.get("person") != person.person:
                continue
            line = row["content"].strip()
            if term not in line:
                continue
            if _CORRECT.search(line):
                resolved.clear()
            match = re.fullmatch(r"我(?:的)?" + re.escape(term) + r"(?:就是|是|叫)([^，,。!！?？\n]{1,32})[。！!]*", line)
            if match and personal_text(line):
                target = directory.lookup(match[1].strip())
                if target.person is not None and target.person != person.person and target.name:
                    resolved.add(target.preferred or target.name)
        if len(resolved) == 1:
            return f"按本人之前在群里的说法，{term}是{resolved.pop()}。"
    return "这层关系没核实过，群里的玩笑不能当真。"
