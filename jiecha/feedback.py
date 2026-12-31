"""用本机已记录的阶段码选择合成回归场景。不得复制真实问题、网页、图片或昵称。"""

import json
from collections import Counter

# 固定映射同时充当输出白名单。聊天、模型输出、工具报错都不能作为标签。
CASES = {
    "supplement": "连发限制与中途插话",
    "cancelled": "首答提交前撤销",
    "lookup_failed": "模拟搜索超时并检查如实告知",
    "lookup_empty": "模拟公开来源不足",
    "lookup_not_sent": "公开主题的口语改写与禁止联网对照",
    "media_missing": "同一秒两种图文顺序",
    "media_ambiguous": "多图歧义与引用原件",
    "review": "有据部分和未核实部分分别检查",
    "correction": "本人更正与旁人转述交错",
    "privacy": "隐私问题与相近的公开问题对照",
    "truncated": "决策截断后重试且不重复调用工具",
    "generation_failed": "生成失败与追问可见性",
    "delivery": "提交前失败、回执不明和过期",
}


def tags(steps, delivery):
    found = set()
    if delivery in ("unknown", "expired", "failed", "blocked"):
        found.add("delivery")
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("data"), dict):
            continue
        kind, data = step.get("event"), step["data"]
        if kind == "delivery" and data.get("stage") in ("supplement", "cancelled"):
            found.add(data["stage"])
        elif kind == "chain" and data.get("merged"):
            found.add("supplement")
        elif kind == "web":
            status = data.get("status")
            if status in ("unavailable", "budget", "timeout"):
                found.add("lookup_failed")
            elif status in ("invalid_terms", "not_public", "skip"):
                found.add("lookup_not_sent")
            elif status == "searched" and not data.get("sources"):
                found.add("lookup_empty")
        elif kind == "media" and data.get("ready") == 0:
            found.add("media_missing")
        elif kind == "media_match" and data.get("status") in ("missing", "ambiguous"):
            found.add("media_" + data["status"])
        elif kind == "denial" and data.get("stage") == "privacy":
            found.add("privacy")
        elif kind == "revision" or (kind == "assessment" and data.get("verdict") != "通过"):
            found.add("review")
        elif kind == "sentence_audit" and data.get("reason") == "corrected":
            found.add("correction")
        elif kind == "model" and data.get("finish") == "length":
            found.add("truncated")
        elif kind in ("error", "failed"):
            found.add("generation_failed")
    return sorted(found)


def summary(home, since):
    """仅读阶段标签，一个请求可对应多个观察项。不能据此自动放宽检查。"""
    from .tracking import _ro_db

    counts = Counter()
    with _ro_db(home) as db:
        if db is not None:
            rows = db.execute("""SELECT json_extract(item.value,'$.data.replay')
                FROM runs r, json_each(r.steps) item
                WHERE r.kind='desktop' AND r.stamp>=? AND json_extract(item.value,'$.event')='delivery'
                AND json_type(item.value,'$.data.replay')='array'""", (since,))
            for row in rows:
                counts.update(k for k in json.loads(row[0]) if isinstance(k, str) and k in CASES)
    return [{"scenario": CASES[tag], "count": count} for tag, count in counts.most_common()]


if __name__ == "__main__":
    import argparse
    import time
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path)
    parser.add_argument("--days", type=int, default=7, choices=range(1, 31))
    opts = parser.parse_args()
    print(json.dumps(summary(opts.home.resolve(), int(time.time()) - opts.days * 86400), ensure_ascii=False))
