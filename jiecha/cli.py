"""本机管理入口。stdin 接收聊天文字，避免把正文写入命令历史和 SSH 审计。"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path

from . import group_knowledge, indexer, ingest, insights, mcp_server, models, people, qdrant, settings, storage, web
from .scope import scoped_agent
from .search import search
from .transport import DesktopTransport, Incoming, MockTransport

EXAMPLE = settings.EXAMPLE


def parser():
    p = argparse.ArgumentParser(prog="jiecha", description="接茬 · 本地群聊助手，正文请从标准输入提供")
    p.add_argument("--home", type=Path, default=Path(os.getenv(settings.HOME_ENV, settings.HOME)))
    p.add_argument("--config", type=Path, help="副号和群配置，默认使用仅模拟的 example.json")
    p.add_argument("--debug", action="store_true", help="输出本地排障异常栈（请勿公开分享含真实数据的调试输出）")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("stats", help="查看档案与向量覆盖量")
    sub.add_parser("vectors", help="同步并核对本机 Qdrant 群聊向量").add_argument(
        "action", choices=("enable", "sync", "disable"))
    if settings.FETCH is not None:
        sub.add_parser("sync", help="从只读桥接源增量导入")
    sub.add_parser("import", help="导入本地 ChatLab / Telegram / Discord 导出目录").add_argument("directory", type=Path)
    sub.add_parser("index", help="补齐语义索引").add_argument("--limit", type=int)
    sub.add_parser("groups", help="列出会话")
    sub.add_parser("people", help="列出成员，按昵称或已确认称呼匹配").add_argument("--name")
    sub.add_parser("aliases", help="仅列出未确认的候选称呼")
    x = sub.add_parser("review", help="确认或否决候选，称呼从标准输入读取")
    x.add_argument("person", type=int)
    x.add_argument("group")
    x.add_argument("decision", choices=("accept", "reject", "undo"))
    for c, helptext in [("profile", "查看人物统计，可选本地模型画像"),
                        ("rewrite", "按指定人物的发言习惯改写，仅私下预览")]:
        x = sub.add_parser(c, help=helptext)
        x.add_argument("person", type=int)
        x.add_argument("--group")
        if c == "profile":
            x.add_argument("--ai", action="store_true")
    for c, helptext in [("search", "检索历史消息"), ("ask", "据历史资料回答并返回出处")]:
        x = sub.add_parser(c, help=helptext)
        x.add_argument("--group")
        x.add_argument("--keyword", action="store_true", help="只使用全文检索")
        x.add_argument("--person", type=int)
        x.add_argument("--since", type=int, help="含起点，Unix 秒")
        x.add_argument("--until", type=int, help="不含终点，Unix 秒")
        x.add_argument("--limit", type=int, default=5, choices=range(1, 21), metavar="1-20")
    sub.add_parser("message", help="按本地行号回看证据").add_argument("id", type=int)
    for c, helptext in [
        ("simulate", "在 mock 中模拟一次收到真实 @"), ("send", "按原文发到指定群"),
        ("draft", "为指定群生成待确认草稿"), ("poll", "读取一次桌面增量"),
        ("watch", "持续轮询当前群，显示计数和草稿编号"), ("recent", "查看副号近期入站文字")]:
        x = sub.add_parser(c, help=helptext)
        x.add_argument("group")
        if c == "send":
            x.add_argument("--request-id", required=True)
    sub.add_parser("preview", help="仅查看草稿，不发送").add_argument("draft_id")
    sub.add_parser("confirm", help="确认有效草稿").add_argument("draft_id")
    w = sub.add_parser("web", help="启动本地回环 Web 工作台服务")
    w.add_argument("--host", default="127.0.0.1", help="监听地址（仅允许 127.0.0.1 / ::1 / localhost）")
    w.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    w.add_argument("--static-dir", type=Path, help="已构建的前端静态目录（默认自动查找 web/dist）")
    ins = sub.add_parser("insights", help="查看单群确定性统计洞察（活跃排行、时段分布与回复互动）")
    ins.add_argument("group", help="目标群 ID")
    ins.add_argument("--since", type=int, help="含起点，Unix 秒")
    ins.add_argument("--until", type=int, help="不含终点，Unix 秒")
    ins.add_argument("--top", type=int, default=10, choices=range(1, 51), metavar="1-50")
    kn = sub.add_parser("knowledge", help="查看单群已沉淀的双时态事件与黑话词条")
    kn.add_argument("group", help="目标群 ID")
    kn.add_argument("--query", default="", help="事件检索关键词")
    kn.add_argument("--as-of", dest="as_of", help="历史回溯时间点（YYYY-MM-DD 或 YYYY-MM-DD HH:MM）")
    kn.add_argument("--limit", type=int, default=10, choices=range(1, 51), metavar="1-50")
    kn.add_argument("--jargon", action="store_true", help="查看本群黑话列表而非事件")
    mcp = sub.add_parser("mcp", help="启动单群物理隔离的只读本地 stdio MCP Server")
    mcp.add_argument("--group", required=True, help="物理绑定的单个群 ID（拒绝私聊与跨群）")
    mcp.add_argument("--keyword", action="store_true", help="仅使用 FTS5 关键词检索（零模型依赖）")
    return p


def _input():
    if sys.stdin.isatty():
        print("请输入一行文字并回车", file=sys.stderr)
        text = sys.stdin.readline()
    else:
        text = sys.stdin.read(8193)
    text = text.removesuffix("\n")
    if not text.strip() or len(text) > 8000:
        raise ValueError("输入为空或过长")
    return text


def _bot_command(args, home):
    cmd = args.command

    def load():
        return json.loads((args.config or EXAMPLE).read_text(encoding="utf-8"))

    cfg = load()
    mode = cfg.get("transport", "mock")
    if mode == "mock":
        transport = MockTransport(cfg["account_id"])
    elif mode == "desktop" and args.config and cmd != "simulate":
        transport = DesktopTransport(cfg["account_id"], cfg["desktop_socket"])
    else:
        raise ValueError("请检查 transport 与命令")

    group = getattr(args, "group", None)
    if cmd in ("preview", "confirm"):
        path = home / "secondary.sqlite3"
        if path.exists():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT room FROM bot_drafts WHERE id=?", (args.draft_id,)).fetchone()
                group = row[0] if row else None
        if not group:
            return {"status": "blocked", "reason": "missing_or_expired"}
    if mode == "desktop" and cmd not in ("poll", "watch"):
        transport.check(group, cfg["groups"][group]["title"])
    bot = scoped_agent(home, group, cfg, load, transport)
    if cmd == 'send':
        return bot.owner_text(args.group, _input(), args.request_id)
    if cmd == 'draft':
        return bot.draft(args.group, _input())
    if cmd == 'confirm':
        return bot.confirm(args.draft_id)
    if cmd == 'preview':
        return bot.preview(args.draft_id)
    if cmd == 'poll':
        return bot.poll(args.group)
    if cmd == 'watch':
        if transport.simulated:
            raise ValueError("持续监听仅用于桌面连接")
        while cfg == load():
            events = bot.poll(args.group)
            if any(e.get("status") == "blocked" for e in events):
                return {"status": "blocked"}
            if events:
                drafts = [e["draft_id"] for e in events if e.get("status") == "draft"]
                print(json.dumps({"events": len(events), "drafts": drafts}), flush=True)
            time.sleep(3)
        return {"status": "stopped", "reason": "config_changed"}
    if cmd == 'recent':
        return bot.recent(args.group)
    if cmd == 'simulate' and transport.simulated:
        event = Incoming(uuid.uuid4().hex, args.group, bot.account_id, "mock-member",
                         _input(), time.time(), (bot.account_id,), live=True, verified=True)
        return bot.handle(event)
    raise ValueError("不支持的命令")


def execute(args):
    home = args.home.expanduser().absolute()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise PermissionError("数据目录须为当前用户独占且权限为 0700，请先执行 chmod 700 并确认不是软链")
    cmd = args.command
    if cmd == "web":
        return web.serve(home, host=args.host, port=args.port, static_dir=args.static_dir)
    if cmd == "mcp":
        return mcp_server.serve_stdio(home, args.group, keyword_only=args.keyword)
    if cmd == "knowledge":
        if args.jargon:
            return group_knowledge.load_jargon(home, args.group, limit=args.limit)
        return group_knowledge.search_events(home, args.group, args.query, as_of=args.as_of, limit=args.limit)
    if cmd == "index":
        return indexer.run_index(home, args.limit)
    if cmd in ("send", "preview", "confirm", "draft", "simulate", "poll", "watch", "recent"):
        return _bot_command(args, home)
    archive = home / "archive.sqlite3"
    write = cmd in ("import", "sync", "vectors", "review")
    opener = storage.readonly if not write and storage.postgres.active(archive) else storage.connect
    with closing(opener(archive)) as conn:
        if cmd == 'stats':
            return indexer.status(conn)
        if cmd == "vectors":
            with indexer.writer_lock(home), indexer.writer_lock(home, "index.lock"):
                if args.action == "disable":
                    with conn:
                        conn.execute("UPDATE qdrant_state SET enabled=0,ready=0")
                    return {"enabled": False}
                return qdrant.reconcile(conn, enable=args.action == "enable")
        if cmd in ('import', 'sync'):
            with indexer.writer_lock(home, wait=cmd == 'sync'):
                if cmd == 'import':
                    return ingest.import_directory(conn, args.directory)
                with tempfile.TemporaryDirectory(dir=home, prefix="ingest-") as tmp:
                    received = settings.FETCH(Path(tmp))
                    return dict(received=received, **ingest.import_directory(conn, tmp))
        if cmd == "groups":
            return [dict(r) for r in conn.execute("""
                SELECT g.group_id,g.group_name,g.kind,count(*) messages,min(timestamp) first_at,
                       max(timestamp) last_at FROM groups g JOIN messages USING(account_id,group_id)
                WHERE g.account_id='main' GROUP BY g.account_id,g.group_id ORDER BY last_at DESC
            """)]
        if cmd == "insights":
            return insights.analyze_group(conn, args.group, since=args.since, until=args.until, top_n=args.top)
        if cmd == "people":
            return people.people(conn, args.name)
        if cmd == "aliases":
            return people.candidates(conn)
        if cmd == "review":
            return people.review(conn, args.person, args.group, _input(), args.decision)
        if cmd == "profile":
            return people.profile(conn, args.person, args.group, models.complete if args.ai else None)
        if cmd == "rewrite":
            return people.rewrite(conn, args.person, args.group, _input(), models.complete)
        if cmd == "message":
            row = conn.execute("SELECT * FROM messages WHERE account_id='main' AND id=?", (args.id,)).fetchone()
            return dict(row) if row else {}
        if cmd in ("search", "ask"):
            storage.map_local(conn)
            query = _input()
            if len(query.encode()) > 960 and not args.keyword:
                raise ValueError("语义问题过长")
            sender = people._person(conn, args.person) if args.person is not None else None
            hits = search(conn, query, group_id=args.group, sender_id=sender, limit=args.limit,
                          since=args.since, until=args.until, embed=None if args.keyword else models.embed)
            if cmd == "search":
                return hits
            answer = models.answer(query, hits)
            coverage = indexer.status(conn)
            answer["index"] = {"mode": "keyword" if args.keyword else "hybrid",
                               "indexed": coverage["indexed"], "chunks": coverage["chunks"]}
            return answer
    raise ValueError("无法识别命令")


_SAFE_ERROR_PREFIXES = (
    "数据目录须为当前用户独占",
    "禁止软链凭据文件",
    "禁止使用软链",
    "当前群与桌面绑定不符",
    "输入为空或过长",
    "请检查 transport 与命令",
    "持续监听仅用于桌面连接",
    "不支持的命令",
    "无法识别命令",
    "语义问题过长",
    "需要一个实际存在的导出目录",
    "无法完整读取导出目录",
    "导出目录包含非普通 JSON 文件",
    "导出文件仍在变化",
    "导出目录中未发现 ChatLab JSON",
    "JSON 无法解析",
    "需要 ChatLab JSON 对象",
    "ChatLab ",
    "无效 ChatLab ",
    "无法识别 ChatLab ",
    "缺少 ChatLab ",
    "不支持的会话格式",
    "导出标识使用了桌面保留前缀",
    "私聊",
    "会话标识冲突",
    "会话类型冲突",
    "单份导出存在重复消息 ID",
    "消息字段类型异常",
    "清单来自不同账号",
    "清单与同目录会话不一致",
    "未配置本地模型凭据",
    "本地模型列表为空",
    "本地模型 ",
    "本地模型没有返回完整答复",
    "向量返回数量或序号异常",
    "向量规格错误",
    "向量库维数不一致",
    "已有同步或索引任务在运行",
    "人物不存在",
    "请核对成员、群与称呼",
    "可用风格示例不足",
    "未配置 PostgreSQL 桥接",
    "未配置 Qdrant 凭据",
    "无法访问本地 Qdrant",
    "Qdrant HTTP ",
    "请先启用",
    "仅允许在主归档",
    "桌面桥未就绪",
    "桌面桥响应不完整",
    "desktop_socket 必须为绝对路径",
    "请核对桌面当前账号",
    "查询不能为空",
    "查询范围无效",
    "本地 Web 服务仅允许",
    "本地 Web 服务端口",
    "静态前端目录",
    "未找到指定群聊",
    "仅允许分析群聊记录",
    "仅允许绑定",
    "无效的 as_of 时间",
    "未找到本地聊天归档",
)


def _format_cli_error(command, exc):
    msg = str(exc).strip() if exc.args else ""
    if any(msg.startswith(prefix) for prefix in _SAFE_ERROR_PREFIXES):
        return f"操作失败 {command}：{msg}"
    if isinstance(exc, ConnectionRefusedError):
        return (
            f"操作失败 {command}：无法连接本机回环服务（127.0.0.1），"
            "请确认本地模型、向量或 Qdrant 服务已启动，并检查 JIECHA_CHAT_PORT / JIECHA_EMBED_PORT / JIECHA_QDRANT_PORT"
        )
    if isinstance(exc, TimeoutError):
        return f"操作失败 {command}：连接或等待本机服务超时，请检查本地服务响应状态"
    if isinstance(exc, FileNotFoundError):
        return (
            f"操作失败 {command}：找不到指定的目录、文件或凭据文件，"
            "请检查命令参数路径或 JIECHA_CHAT_KEY_FILE 配置"
        )
    if isinstance(exc, PermissionError):
        return f"操作失败 {command}：权限校验未通过，请检查目录 0700 权限、文件属主或群绑定配置"
    return f"操作失败 {command} ({type(exc).__name__})，请检查路径、配置、数据格式和本地服务（可加 --debug 查看本地排障堆栈）"


def main():
    os.umask(0o077)
    args = parser().parse_args()
    try:
        result = execute(args)
        if args.command in ("web", "mcp"):
            return int(result or 0)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if getattr(args, "debug", False):
            import traceback
            traceback.print_exc(file=sys.stderr)
        # 默认不打印未受检异常原文，避免携带文件路径、凭据或聊天原文。
        print(_format_cli_error(args.command, exc), file=sys.stderr)
        return 1
    return 0
