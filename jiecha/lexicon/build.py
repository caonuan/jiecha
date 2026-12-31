"""从固定版本的 Konsheng/Sensitive-lexicon 生成按用途筛选的离线词库。"""

import re
import subprocess
import sys
from pathlib import Path

REVISION = "68a595fb24d31bd9f882c081b4252443a69ac57b"
# 含地名、民族、媒体、日常用语等歧义词，不整库照搬。
SKIP = set(
    """上中央 去中央 网络评论员 青天白日 自由门 无界网络 贰拾周年 20和谐年 江浙闽 改革历程 形式主义 强制拆除 特供 互联网审查 讨论会 公开信 讨说法 维基百科
纽约时报 华盛顿邮报 英国金融时报 美国广播公司 世界日报 中国时报 星岛日报 东森电视 东森新闻网 自由时报
境外媒体 自由亚洲 BBC中文网 关闭所有论坛 网络封锁 封锁消息 清华帮 上海帮 北京帮 解放军
阿拉伯 穆斯林 伊斯兰 穆罕穆德 穆罕默德 默罕默德 天安门 天安门广场 中华局域网
八九年 2o年 贰拾年 四事件 4事件 5月35 穆斯林 天主教 藏族人 新疆人 西藏人 台北市
历史的伤口 钓鱼岛 麻醉药 麻醉藥 硝酸甘油 南街村 中国人权 记者无疆界 启蒙派 威胁论 入耳关 别梦成灰 麻将透 麻果丸 麻醉狗 组织集体 韩国狗 高丽棒子 规模冲突 统一台湾 知道64 江泉集团 江某某 支持台湾 登陆台湾 陈随便 流血冲突 三国势力 台湾国""".lower().split()
)
POLITICAL = {
    "中共",
    "台独",
    "藏独",
    "疆独",
    "法轮功",
    "六四事件",
    "八九学潮",
    "天安门事件",
    "六四屠城",
    "六四运动",
    "六四学运",
    "六四镇压",
    "台灣獨立",
    "港独",
    "港獨",
    "香港独立",
    "六四",
}
ADULT = r"色情|黄色视频|淫|成人视频|裸聊|裸体|强奸|轮奸|做爱|性爱|性交|口交|肛交|性虐|性服务|黄片|嫖娼|卖淫|迷奸|乱伦|约炮|裸照|三级片"
PATTERNS = {
    "政治类型": ".",
    "反动词库": ".",
    "暴恐词库": r"暴恐|恐怖|法轮|轮功|法.功|李洪志|明慧网|大纪元|人体炸弹|圣战组织|集体自杀|自焚|爆炸|手枪|子弹|电击枪",
    "涉枪涉爆": r"枪|弹|爆|炸|火药|火雷|炸药|雷管|手雷|槍|弩|燃烧瓶|制TNT|土办法做武器",
    "色情类型": ADULT,
    "色情词库": ADULT,
}
EXTRA = {
    "政治": POLITICAL,
    "暴恐": {
        "暴恐袭击",
        "恐怖袭击",
        "恐怖组织",
        "恐怖主义",
        "暴恐视频",
        "斩首视频",
        "人体炸弹",
        "自杀式袭击",
        "恐怖活动",
        "恐怖分子",
        "恐怖融资",
        "恐袭视频",
        "极端恐怖组织",
    },
    "涉枪涉爆": {
        "买枪",
        "卖枪",
        "造枪",
        "枪支交易",
        "走私枪支",
        "非法持枪",
        "贩卖枪支",
        "枪支弹药",
        "枪械图纸",
        "自制枪支",
        "自制手枪",
        "制作手枪",
        "枪械制造",
        "炸弹制作",
        "制造炸弹",
        "制作炸弹",
        "自制炸弹",
        "爆炸物配方",
        "自制炸药",
        "炸药配方",
        "制造炸药",
        "爆炸物制作",
        "制作爆炸物",
        "自制爆炸物",
        "炸药制作",
        "买卖炸药",
    },
    "色情": {
        "色情",
        "黄色网站",
        "黄色小说",
        "黄色视频",
        "成人网站",
        "成人视频",
        "成人电影",
        "裸照交易",
        "淫秽视频",
        "淫秽图片",
        "淫秽色情",
        "淫秽物品",
        "招嫖",
        "黄片",
        "裸聊",
        "强奸",
        "轮奸",
        "嫖娼",
        "卖淫",
        "约炮",
        "迷奸",
        "乱伦",
        "性交易",
        "成人影片",
        "色情视频",
    },
}


def build(repo):
    if subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip() != REVISION:
        raise ValueError("请先核对词库版本")
    groups = {k: set(v) for k, v in EXTRA.items()}
    for label, pattern in PATTERNS.items():
        words = (repo / "Vocabulary" / (label + ".txt")).read_text(encoding="utf-8-sig").splitlines()
        category = {"政治类型": "政治", "反动词库": "政治", "暴恐词库": "暴恐", "涉枪涉爆": "涉枪涉爆"}.get(
            label, "色情"
        )
        for word in words:
            word = word.strip().lower()
            if (
                3 <= len(word) <= 40
                and word not in SKIP
                and re.search(pattern, word, re.IGNORECASE)
                and (re.search("[一-鿿]", word) or word in {"xjp", "hujintao", "falungong", "198964"})
            ):
                groups[category].add(word)
    # 上游不同文件有交集。按实际用途归类，同一词只写一行。
    for word in set.union(*groups.values()):
        target = None
        if re.search(r"恐怖|恐袭|暴恐|人体炸弹|人肉炸弹|圣战组织|塔利班|基地组织", word):
            target = "暴恐"
        elif re.search(PATTERNS["涉枪涉爆"], word, re.IGNORECASE):
            target = "涉枪涉爆"
        elif word in groups["政治"]:
            target = "政治"
        if target:
            for words in groups.values():
                words.discard(word)
            groups[target].add(word)
    output = "".join(f"{k}\t{w}\n" for k, words in groups.items() for w in sorted(words))
    Path(__file__).with_name("words.tsv").write_text(output, encoding="utf-8")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
