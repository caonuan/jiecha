"""虚构的连发、撤销与图片关联测试，不调用模型或真实消息通道。"""
import inspect
import io
from concurrent.futures import Future
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from .. import listener_store as listener, live, media_query


BURSTS = (
    ("合并", (("甲", "除了快闪店"),)),
    ("合并", (("甲", "不要收费的"),)),
    ("合并", (("甲", "只看东馆"),)),
    ("合并", (("甲", "预算三十以内"),)),
    ("合并", (("甲", "补充，只看折纸展"),)),
    ("合并", (("乙", "路过"), ("甲", "预算三十以内"))),
    ("合并", (("甲", "更正，改成画展"),)),
    ("合并", (("甲", "离星空塔近一点"), ("甲", "周六能开的"))),
    ("合并", (("乙", "我投西馆"), ("甲", "限纸星区"))),
    ("合并", (("甲", "别联网了"),)),
    ("取消", (("甲", "别回了"),)),
    ("取消", (("乙", "嗯"), ("甲", "不用回答了"))),
    ("独立", (("乙", "别回了"),)),
    ("独立", (("乙", "预算三十以内"),)),
    ("独立", (("甲", "@助手\u2005纸星灯有几盏"),)),
    ("独立", (("甲", "@乙 预算三十以内"),)),
    ("独立", (("甲", "谢谢"),)),
    ("独立", (("甲", "我先去看展啦"),)),
    ("独立", (("甲", "补充一下\n引用乙的消息：只要东馆"),)),
    ("独立", (("甲", "@乙 你呢"), ("甲", "预算三十以内"))),
)
PICTURES = (
    ("图在前", ("甲图", "甲问"), "可用"),
    ("图在后", ("甲问", "甲图"), "可用"),
    ("旁人插话", ("甲问", "乙文", "甲图"), "可用"),
    ("其他人补图", ("甲问", "乙图"), "不关联"),
    ("两张未指明", ("甲问", "甲图", "甲图"), "不猜"),
    ("换题再发图", ("甲问", "甲另问", "甲图"), "不关联"),
    ("纯图", ("甲图",), "不触发"),
)


def event(i, speaker, body):
    return dict(id=f"{i:024x}", sender="display:" + speaker, body=body)


def burst_case(follow, during, expected):
    jobs = []

    def submit(fn, req, expires):
        result = Future()
        jobs.append((result, req.question))
        return result

    with TemporaryDirectory() as root, patch.object(live.Session, "bot") as bot, redirect_stdout(io.StringIO()):
        exchange = Mock(side_effect=AssertionError("禁止真实投递"))
        session = live.Session(Path(root), ("room", "样本", "助手"), exchange, Mock(submit=submit))
        delivery = bot.return_value._deliver
        delivery.return_value = dict(status="sent")
        base = "推荐几个云朵城的纸艺馆"
        question = event(1, "甲", "@助手\u2005" + base)
        extra = [event(i, *pair) for i, pair in enumerate(follow, 2)]
        if during:
            session.tick([question])
            session.tick(extra)
        else:
            session.tick([question, *extra])
        first = None
        for job, prompt in jobs[:1] if expected == "取消" else jobs:
            if len(jobs) > 5:
                break
            job.set_result(("继续", "模拟答复"))
            session.tick([])
            if delivery.called:
                first = prompt
                break
        exchange.assert_not_called()
        goal = base
        if expected == "合并":
            goal += "".join("\n" + body for who, body in follow if who == "甲")
        if expected == "取消":
            goal = None
        return dict(passed=first == goal and (goal is not None or not session.pending),
                    first=first, sent=delivery.call_count, expected=expected)


def picture_case(order, expected):
    with TemporaryDirectory() as folder, patch.object(live.Session, "bot"):
        home = Path(folder)
        with listener.database(home) as db:
            listener.bind(db, "临时群")
            state = db.execute("SELECT * FROM desktop_listener").fetchone()
            group = state["gid"]
            events = []
            for i, item in enumerate(order, 1):
                ev = event(i, item[0], {"图": "[图片]", "问": "@助手\u2005这张图好不好笑",
                                       "文": "路过", "另问": "@助手\u2005今天下雨吗"}[item[1:]])
                if item[1:] == "图":
                    ev.update(media="image", file=dict(token=str(i)*32, sha="f"*64, size=3))
                events.append(ev)
            batch = []
            frame = dict(events=events, gap=False, unknown=0, cursor=[f"{i:064x}" for i in range(len(events))])
            opts = {"include_media": True} if "include_media" in inspect.signature(listener.save).parameters else {}
            listener.save(db, state, frame, 100, inserted=batch, unread=len(events), **opts)
        session = live.Session(home, (group, "临时群", "助手"), Mock(side_effect=AssertionError),
                               Mock(submit=Mock(return_value=Future())))
        session.tick(batch)
        if not session.pending:
            return dict(passed=expected == "不触发", triggered=False)
        req = session.pending[1]
        opts = {}
        after = getattr(req, "media_after", ())
        if len(after) == 1:
            opts["attachment"] = (req.sender, *after[0])
        matches = media_query.catalog(home, group, 101, req.event_id, **opts)
        ids = [m["event_id"] for m in matches]
        wanted = [e["id"] for e in events if e["sender"] == "display:甲" and e.get("media")]
        ok = {"可用": ids == wanted and len(ids) == 1, "不关联": not ids and not after,
              "不猜": len(after) == 2 and not ids, "不触发": False}[expected]
        return dict(passed=ok, candidates=len(ids), after=len(after), triggered=True)


def results():
    for i, (expect, follow) in enumerate(BURSTS, 1):
        for during in (False, True):
            yield dict(case=f"B{i:02}-{int(during)}", **burst_case(follow, during, expect))
    for label, order, expect in PICTURES:
        yield dict(case="图片-" + label, **picture_case(order, expect))


if __name__ == "__main__":
    checks = list(results())
    print(f"通过 {sum(r['passed'] for r in checks)}/{len(checks)}")
    raise SystemExit(not all(r["passed"] for r in checks))
