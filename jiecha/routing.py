"""侧栏调度。优先回到已有答复的群，生成期间继续接收其他群的提及，重启时仅恢复有近期回执的引用。"""


class Schedule:
    def __init__(self, primary, *, idle_return=4.0):
        self.primary = primary
        self.idle_return = idle_return
        self.previous = {}
        self.started = False
        self.sampled = {}
        self.queue = {}
        self.failed = {}
        self.idle_since = None

    def choose(self, rows, active, known, busy, now, *, ready=None):
        self.sampled[active] = now
        visible = {r["title"]: r for r in rows}
        for title, row in visible.items():
            count = row["unread"]
            if row["selected"] or not count or title == active:
                self.queue.pop(title, None)
                continue
            if title not in known and not row["mention"]:
                continue
            old = self.previous.get(title)
            if not old or old["token"] != row["token"]:
                # 已经挂着的未读，即使列表重新排序也不能整批进入自动回复。
                prior = old["unread"] if old and not old["selected"] else 0
                added = max(0, count-prior) if self.started else 0
                since = now
                # 越过一屏时，要能证明未读从零开始增长，不能仅凭会话挂着 @ 标记。
                from_zero = bool(old and not prior and now-old["seen"] <= 15)
                if title in self.queue:
                    queued = self.queue[title]
                    if queued["fresh"] and now-queued["since"] <= 60:
                        since = queued["since"]
                        added = min(count, queued["fresh"]+added)
                        from_zero = queued["from_zero"] and count >= prior
                self.queue[title] = dict(row, fresh=added, since=since, from_zero=from_zero,
                                         startup=not self.started and title in known)
        self.started = True
        self.previous.update({k: dict(v, seen=now) for k, v in visible.items()})
        if busy:
            self.idle_since = None
            if ready is None:
                return None
        elif self.idle_since is None:
            self.idle_since = now
        # 已生成的回答按有效期排序。重新读取当前侧栏的 token，绝不用离开时的坐标。
        for title, _ in sorted((ready or {}).items(), key=lambda pair: pair[1]):
            row = visible.get(title)
            if (not row or title == active or row["selected"] or title not in known
                    or self.failed.get(row["token"], 0) > now):
                continue
            job = self.queue.get(title) or dict(row, fresh=0, since=now)
            return dict(job, last_sample=self.sampled.get(title), returning=True)
        eligible = [r for k, r in self.queue.items()
                    if k in visible and visible[k]["token"] == r["token"]
                    and self.failed.get(r["token"], 0) <= now
                    and (not busy or r["mention"] or now-r["since"] >= 2)]
        if eligible:
            chosen = min(eligible, key=lambda r: (not r["mention"], r["since"]))
            return dict(chosen, last_sample=self.sampled.get(chosen["title"]))
        if busy:
            return None
        # 本人原文命令的目标固定为默认群；活跃群内保留停留窗口，避免每 4 秒无谓来回切群。
        home = visible.get(self.primary)
        if active != self.primary and home and not home["unread"] and now-self.idle_since >= self.idle_return:
            if self.failed.get(home["token"], 0) <= now:
                return dict(home, fresh=0, since=now, last_primary=self.sampled.get(self.primary))
        return None

    def switched(self, item, ok, now):
        if ok:
            self.queue.pop(item["title"], None)
            self.previous.pop(item["title"], None)
            self.idle_since = None
        else:
            self.failed[item["token"]] = now + (2 if item.get("returning") else 30)
        self.failed = {k: t for k, t in self.failed.items() if t > now}


def triggers(inserted, frame, visit, now, continuous, *, resume_at=None):
    if not continuous or frame.get("resumed"):
        return []
    if frame["gap"]:
        # 旧游标断开不代表本次侧栏新增长的未读也已过期。只取新入库且仍在屏尾的明确提及。
        # 不继承侧栏的会话级 @，会话层按正文（剔除引文后）核实是否叫了副号。
        if (not frame.get("recovered") or not visit or visit.get("startup")
                or not 0 < visit["fresh"] <= visit["unread"] or not 0 <= now - visit["since"] <= 60):
            return []
        tail = frame.get("tail", ())
        if len(tail) < visit["fresh"] or len(tail) != len(set(tail)):
            return []
        fresh = set(tail[-visit["fresh"]:])
        return [dict(e, direct_only=True) for e in inserted if e["id"] in fresh
                and ("@" in e["body"] or "＠" in e["body"])]
    if frame.get("recovered"):
        if (not visit or not visit.get("from_zero") or not visit.get("mention")
                or not visit["fresh"] or visit["fresh"] != visit["unread"]
                or not 0 <= now-visit["since"] <= 60):
            return []
        # 已接回旧游标，且同一批未读覆盖的气泡数与侧栏相符。仅接受明确点名副号。
        tail = frame.get("anchored_tail", ())
        if len(tail) != visit["unread"] or len(set(tail)) != len(tail):
            return []
        return [dict(e, direct_only=True) for e in inserted if e["id"] in tail
                and ("@" in e["body"] or "＠" in e["body"])]
    if visit is None:
        return inserted
    # 空闲返回默认群时，点击到首帧之间可能刚好收到 @，侧栏已经没有未读数。
    # 只接续本进程一分钟内采样过的默认群，且只用游标之后首次入库的增量。
    last = visit.get("last_sample") if visit.get("returning") else visit.get("last_primary")
    if last is not None and not visit["unread"] and 0 <= now-last <= 60:
        return inserted
    if not 0 <= now-visit["since"] <= 60:
        return []
    if not visit["fresh"]:
        # 首次扫描没有上一次未读数。只把已知群旧游标之后、确实位于未读尾部的
        # 新引用交给会话层核验，普通发言和 @ 不从这里进入回复队列。
        tail = frame.get("tail", ())
        if (resume_at is None or not visit.get("startup") or not visit["unread"]
                or len(tail) != visit["unread"] or len(set(tail)) != len(tail)):
            return []
        from .dialogue import split_quote
        candidates = []
        for event in inserted:
            if event["id"] in tail:
                body, quote = split_quote(event["body"])
                if body and quote and "@" not in body and "＠" not in body:
                    candidates.append(dict(event, startup_quote_at=resume_at))
        return candidates
    ids = set(frame.get("tail", [])[-visit["fresh"]:])
    # 侧栏取数到点开对话之间可能再来一条，把先到的 @ 挤出未读尾部。
    # 只接续本进程刚看过、游标连续且无积压的群。额外提及仍由会话层核对昵称和引用。
    sampled = visit.get("last_sample")
    recent = (sampled is not None and 0 <= now-sampled <= 60 and visit["fresh"] == visit["unread"])
    events = [e for e in inserted if e["id"] in ids or
              (recent and ("@" in e["body"] or "＠" in e["body"]))]
    # 进群后有多条新消息时，不能把会话级提示套到最后一条。
    if (visit.get("mention") and visit["unread"] == 1 and len(inserted) == 1
            and len(frame.get("events", inserted)) == 1 and inserted[0]["id"] in ids):
        return [dict(events[0], mentioned=True)]
    return events
