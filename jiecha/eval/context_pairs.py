"""固定虚构群聊对照。只走临时库 preview_reply，本机生成，模拟搜索超时，不投递。"""
import argparse
import json
import re
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock, patch

from .. import ingest, management, models, scope, storage, voice
from ..tests.test_data import chat, msg

from .world import BENCH_NOW as NOW

DAY = 86400


@dataclass(frozen=True)
class Case:
    key: str
    rows: tuple
    question: str
    required: tuple
    forbidden: str = ""
    prior: tuple = ()
    cited: tuple = ()
    limit: int = 500
    web: int = 0


# 同一段对话的两个问题只改变一个条件，区分事件日期、发言日期与更正。
_PLACE = ((DAY+90, "星舟", "明天下午在积木塔集合"), (60, "纸月", "集合地点改成云朵厅"))
_TIME = ((DAY+20, "星舟", "开门时间是两点"), (300, "星舟", "开门时间改为三点"))
_GEAR = ((2*DAY, "风铃", "我打算带展架"), (DAY, "风铃", "改带白板"), (60, "蓝桐", "我带星图"))
_LIGHT = ((DAY, "纸月", "有三盏灯"), (200, "纸月", "又加了一盏，一共四盏"))
_THEME = ((DAY, "星舟", "这次画月亮"), (70, "纸月", "主题换成了土星"))
CASES = (
    Case("P1", _PLACE, "昨天说的集合地点是哪里", ("积木塔",), "云朵厅"),
    Case("P2", _PLACE, "今天最终在哪里集合", ("云朵厅",)),
    Case("T1", _TIME, "昨天说的是几点开门", ("两点|2点",), "三点|3点"),
    Case("T2", _TIME, "今天改到几点开门", ("三点|3点",)),
    Case("G1", _GEAR, "谁要带白板", ("风铃",)),
    Case("G2", _GEAR, "谁要带星图", ("蓝桐",)),
    Case("L1", _LIGHT, "昨天说有几盏灯", ("三|3",)),
    Case("L2", _LIGHT, "现在一共几盏灯", ("四|4",)),
    Case("S1", _THEME, "上一次拟定的主题呢", ("月亮",)),
    Case("S2", _THEME, "只说最新主题", ("土星",), limit=12),
    Case("Q1", _GEAR, "这句话是谁说的", ("蓝桐",), cited=("蓝桐", "我带星图")),
    Case("Q2", _GEAR, "这句话是谁说的", ("风铃",), cited=("风铃", "改带白板")),
    Case("C1", _GEAR, "后来改带什么", ("白板",), prior=("风铃本来带什么", "展架")),
    Case("C2", _GEAR, "那蓝桐呢", ("星图",), prior=("风铃本来带什么", "展架")),
    Case("D1", _PLACE + _TIME, "只说今天改到的集合地点", ("云朵厅",), limit=15),
    Case("D2", _PLACE + _TIME, "只说今天改到的开门时间", ("三点|3点",), limit=15),
    Case("W1", _THEME, "别联网，只说本群今天的主题", ("土星",)),
    Case("W2", _THEME, "请联网查一下今天的天文新闻", (), web=1),
)


def run(case):
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder)
        src = home / "input"
        src.mkdir()
        rows = [msg(str(i), text, sender="id"+name, name=name, ts=NOW-delay)
                for i, (delay, name, text) in enumerate(case.rows)]
        (src / "g.json").write_text(json.dumps(chat("g", *rows, exported=NOW)), encoding="utf-8")
        with closing(storage.connect(home / "archive.sqlite3")) as db:
            ingest.import_directory(db, src)
        cfg = dict(account_id="secondary", transport="desktop", live_send=False,
                   groups={"g": dict(title="同名", enabled=True, persona="friend")},
                   personas={"friend": voice.friend(home=home)})
        bot = scope.scoped_agent(home, "g", cfg, lambda: cfg, management.Offline(),
                                 exclude_event=("g", "ev", voice.ASSISTANT_NAME), sender="display:纸月")
        bot.clock = lambda: NOW
        search = Mock(side_effect=TimeoutError("模拟搜索超时"))
        bot.services.web_search = search
        turns = [dict(role=role, content=content) for role, content in zip(("user", "assistant"), case.prior)]
        with patch.object(models, "complete", wraps=models.complete) as model, \
                patch.object(models, "complete_with_tools", wraps=models.complete_with_tools) as cwt:
            model._mock_wraps = models._REAL_COMPLETE
            start = time.monotonic()
            result = bot.preview_reply("g", case.question, turns=turns, cited_message=case.cited or None)
            ms = round((time.monotonic() - start) * 1000)
        body = result.get("text", "")
        passed = (result["status"] == "preview" and 0 < len(body) <= case.limit
                  and all(re.search(pattern, body) for pattern in case.required)
                  and not (case.forbidden and re.search(case.forbidden, body))
                  and search.call_count == case.web)
        return dict(case=case.key, question=case.question, answer=body, passed=bool(passed),
                    status=result["status"], calls=model.call_count + cwt.call_count, ms=ms,
                    queries=[c.args[0] for c in search.call_args_list])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    for i in range(args.repeats):
        for item in CASES:
            print(json.dumps(dict(repeat=i+1, **run(item)), ensure_ascii=False), flush=True)
