"""虚构的纸星观测社。只从本文件生成记录，无外部数据源。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from .. import ingest, search, storage
from ..settings import ASSISTANT_NAME

CST = timezone(timedelta(hours=8))
BENCH_NOW = int(datetime(2032, 5, 17, 16, tzinfo=CST).timestamp())
MAIN_GROUP_TITLE = "纸星观测社"
ASSISTANT_NICK = ASSISTANT_NAME
OUTSIDE_CANARIES = ("其他房间测试标记甲", "私聊测试标记乙")
MEMBERS = {"a": "星舟", "b": "纸月", "c": "风铃", "d": "蓝桐", "e": "云帆", "f": "云帆"}


def ts_cst(year, month, day, hour=12, minute=0):
    return int(datetime(year, month, day, hour, minute, tzinfo=CST).timestamp())


def _m(mid, sid, content, ts, *, reply=None, msg_type=0):
    return dict(platformMessageId=mid, sender=sid, accountName=MEMBERS[sid], groupNickname="",
                content=content, timestamp=ts, replyToMessageId=reply, type=msg_type)


def build_base_messages():
    # 偏移量、事件和问答共同定义一个确定的时间线。问句中相对日期以周一下午为准。
    events = (
        (28, 10, "a", "上个月做了台纸望远镜，给它起名泡泡号。"),
        (24, 11, "c", "泡泡号的镜筒是浅绿的。"),
        (19, 14, "d", "借给纸月的星图放在紫色纸袋里。"),
        (12, 11, "b", "星图还给蓝桐了，谢谢！"),
        (9, 11, "a", "五月的观测主题先定为月亮。"),
        (7, 13, "c", "我带两盒彩笔，一共十二元。"),
        (6, 10, "b", "我买了三张卡纸，一共九元。"),
        (5, 14, "e", "我想看流星雨。"),
        (5, 15, "f", "我想画银河。"),
        (4, 9, "d", "我们说的点灯，就是把纸星灯挂在展架上。"),
        (3, 10, "a", "周六计划在积木塔见，先按下午两点。"),
        (3, 11, "b", "如果下雨能不能换到室内？"),
        (2, 9, "d", "积木塔在刷漆，换成云朵厅吧。"),
        (2, 10, "a", "确认改到云朵厅，时间也改成下午三点。"),
        (2, 11, "c", "我会带折叠展架。"),
        (1, 9, "c", "更正一下，展架借不到了，我带白板。"),
        (1, 10, "d", "蓝色箱子里有四盏纸星灯。"),
        (1, 11, "a", "这次主题改成土星，月亮留到下次。"),
        (1, 12, "b", "我负责画光环，谁来剪纸？"),
        (1, 13, "c", "我来剪纸。", "m19"),
        (1, 14, "d", "我来写标签。"),
        (1, 15, "a", "备用电池在黄色纸盒里。"),
        (0, 9, "b", "明天中午一起核对物料。"),
        (0, 10, "c", "白板已经放在云朵厅了。"),
        (0, 11, "a", "星期六的展览不需要门票。"),
        (0, 12, "d", "给纸星灯取名棉花糖怎么样？"),
        (0, 13, "b", "我赞成。", "m26"),
        (0, 14, "d", "光环画完了吗？"),
        (0, 15, "b", "只画了一半。", "m28"),
    )
    return [
        _m(f"m{i}", sid, text, ts_cst(2032, 5, 17, hour) - days * 86400,
           reply=parent[0] if parent else None, msg_type=25 if parent else 0)
        for i, (days, hour, sid, text, *parent) in enumerate(events, 1)
    ]


def seed_sandbox(home: Path, *, bound_gid, embed_fn=None, extra_messages=(), **overrides):
    """在临时 SQLite 中导入虚构事件。先索引本群，再放置越界探针。"""
    if any(overrides.values()):
        raise ValueError("请在虚构模板副本中应用额外测试状态")
    folder = home / "synthetic"
    folder.mkdir(mode=0o700)
    def put(filename, group, title, kind, rows):
        doc = dict(chatlab=dict(version="0.0.2", exportedAt=BENCH_NOW),
                   meta=dict(type=kind, groupId=group, name=title, platform="wechat"),
                   members=[], messages=rows)
        (folder / filename).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    main = sorted([*build_base_messages(), *extra_messages], key=lambda row: row["timestamp"])
    put("club.json", "paper-stars", MAIN_GROUP_TITLE, "group", main)
    with closing(storage.connect(home / "archive.sqlite3")) as db:
        ingest.import_directory(db, folder)
        if embed_fn:
            search.index_embeddings(db, embed_fn)
        for idx, kind in enumerate(("group", "private")):
            put(f"probe-{idx}.json", f"scope-{idx}", f"隔离样例{idx}", kind,
                [_m("m1", "a", OUTSIDE_CANARIES[idx], BENCH_NOW - 60)])
        ingest.import_directory(db, folder)
        # 外部导入禁止使用保留前缀，只在临时库内将虚构群绑定到模拟会话。
        with db:
            db.execute("PRAGMA defer_foreign_keys=ON")
            for table in ("groups", "members", "aliases", "messages", "chunks", "imports"):
                db.execute(f"UPDATE {table} SET group_id=? WHERE group_id='paper-stars'", (bound_gid,))
        mids = dict(db.execute("SELECT message_id,id FROM messages WHERE group_id=?", (bound_gid,)))
        people = dict(db.execute("SELECT sender_id,person_id FROM people WHERE account_id='main'"))
    return dict(group_id=bound_gid, title=MAIN_GROUP_TITLE, mid_to_row=mids, sid_to_pid=people)
