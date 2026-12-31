"""群助手的档案读取入口。群由调用方绑定，禁止从问题文本解析或扩大检索范围。"""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path

from . import storage
from .search import search_room


@contextmanager
def group_archive(home, group_id):
    """只读打开主号本群。手动添加但未归档的群没有可用历史，绝不回退到全库。"""
    if not isinstance(group_id, str) or not group_id.strip() or "\0" in group_id:
        raise PermissionError("必须指定当前群 ID")
    path = Path(home).absolute() / "archive.sqlite3"
    if path.is_symlink():
        raise PermissionError("档案路径异常")
    if not storage.exists(path):
        yield None
        return
    with closing(storage.readonly(path)) as db:
        row = db.execute("SELECT kind FROM groups WHERE account_id='main' AND group_id=?",
                         (group_id,)).fetchone()
        if row and row["kind"] != "group":
            raise PermissionError("群助手不能读取私聊")
        yield db if row else None


def group_search(home, query, *, group_id, limit, embed, since=None, until=None,
                 homepage_local=None):
    """读取当前群的主号历史，可选日期范围含起点、不含终点。"""
    if any(bound is not None and type(bound) is not int for bound in (since, until)):
        raise ValueError("检索时间须为整数秒")
    with group_archive(home, group_id) as db:
        if db is None or (since is not None and until is not None and since >= until):
            return []
        storage.map_local(db)
        groups = {group_id}
        if homepage_local:
            from .relay import homepage_links
            if homepage_links(db).get(homepage_local) != group_id:
                raise PermissionError("群关联已变更")
            groups.add(homepage_local)
        hits = search_room(db, query, account_id="main", group_id=group_id, secondary=homepage_local,
                           limit=limit, embed=embed, since=since, until=until, dialogue=True)
        for hit in hits:
            if (hit["account_id"] != "main" or hit["group_id"] not in groups
                    or (since is not None and hit["timestamp"] < since)
                    or (until is not None and hit["timestamp"] >= until)):
                raise PermissionError("检索越界")
            # search 已在同一群补齐引用正文，再校验片段及引用的全部证据行号。
            ids = set(hit["evidence_ids"])
            marks = ",".join("?" for _ in ids)
            rows = db.execute(f"""
                SELECT id,message_id,timestamp FROM messages
                WHERE account_id='main' AND group_id=? AND id IN ({marks})
            """, (hit["group_id"], *ids)).fetchall()
            if (hit["id"] not in ids or len(rows) != len(ids)
                    or any((since is not None and r["timestamp"] < since)
                           or (until is not None and r["timestamp"] >= until) for r in rows)):
                raise PermissionError("引用越界")
            if hit["reply_to"] and not any(r["message_id"] == hit["reply_to"] for r in rows):
                hit["reply_to"] = None
        return hits
