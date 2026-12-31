"""群内作品按微信父消息编号续改。桌面回执和微信平台编号分别存储。"""
from __future__ import annotations

from . import mac_match, media_store, tasks


def _same_picture(home, job, archived):
    """微信会缩放和压缩。画面只作二次校验，不靠相似度选择版本。"""
    left = job["sha"], job["size"]
    right = archived["sha"], archived["size"]
    if left == right:
        return media_store.present(home, *left)
    a, (w, h) = mac_match.sample(home, *left)
    b, (x, y) = mac_match.sample(home, *right)
    if abs(w*y-h*x) > 3*max(w, h, x, y):
        return False
    delta = [abs(m-n) for m, n in zip(a, b)]
    return sum(delta) <= len(delta)*6 and sum(d > 35 for d in delta) <= len(delta)*0.025


def published(home, archive, local, title, photo, original):
    """photo 已通过 quote_sync.photo 的群、作者、提问、平台父消息核验。"""
    mid, gid, platform, _ = photo
    with tasks.database(home) as db:
        exact = db.execute("""SELECT j.* FROM image_posts p JOIN jobs j USING(id)
            WHERE p.gid=? AND p.title=? AND p.main_gid=? AND p.platform=?""",
            (local, title, gid, platform)).fetchone()
        if exact:
            if exact["state"] != "done" or exact["asset"] != "image":
                raise ValueError
            return exact
        if not original or not db.execute("""SELECT 1 FROM image_posts
                WHERE gid=? AND title=? AND platform IS NULL LIMIT 1""", (local, title)).fetchone():
            return None
        # 首次引用新成品时，为已确认的出站气泡补上正式消息编号。
        # 引用图片的正式行可能没有 reply_to，不能用它回查上一轮指令。
        row = archive.execute("""SELECT timestamp,sender_id FROM messages WHERE id=?
            AND account_id='main' AND group_id=? AND message_id=? AND type=1""",
            (mid, gid, platform)).fetchone()
        if not row or row[1] == "UNKNOWN":
            return None
        stamp, sender = row
        candidates = db.execute("""SELECT p.sent,p.platform,j.* FROM image_posts p
            JOIN jobs j USING(id) JOIN photo_replies r USING(id)
            WHERE p.gid=? AND p.title=? AND p.sent BETWEEN ? AND ?
              AND r.status='sent' AND j.state='done' AND j.asset='image'""",
            (local, title, stamp-10, stamp+10)).fetchall()
    if len(candidates) != 1 or candidates[0]["platform"] is not None:
        return None
    job = candidates[0]
    # 同一时间窗口的出站图片和发送回执都必须唯一。昵称不能证明身份。
    rows = archive.execute("""SELECT id FROM messages WHERE account_id='main' AND group_id=?
        AND sender_id=? AND type=1 AND timestamp BETWEEN ? AND ? AND left(message_id,8)<>'desktop:'""",
        (gid, sender, job["sent"]-10, job["sent"]+10)).fetchall()
    if len(rows) != 1 or rows[0][0] != mid or not _same_picture(home, job, original):
        return None
    with tasks.database(home) as db:
        if not db.execute("""UPDATE image_posts SET main_gid=?,platform=?
                WHERE id=? AND platform IS NULL""", (gid, platform, job["id"])).rowcount:
            return None
    return job


def check_branch(db, job, history):
    """自动和人工批准的群内续改都只可继承本群已发出的作品，禁止拼入个人分支。"""
    current = db.execute("SELECT gid,title,status FROM photo_replies WHERE id=?", (job["id"],)).fetchone()
    if not current or current["status"] != "waiting" or not history:
        raise ValueError
    child = job
    group = None
    for parent in reversed(history):
        post = db.execute("""SELECT main_gid FROM image_posts WHERE id=? AND gid=? AND title=?
                             AND platform IS NOT NULL""", (parent["id"], current["gid"], current["title"])).fetchone()
        if (not post or (group and group != post[0]) or parent["id"] != child["parent"]
                or parent["asset"] != "image" or parent["state"] != "done"
                or (child["src_sha"], child["src_size"]) != (parent["sha"], parent["size"])):
            raise ValueError
        child, group = parent, post[0]
    if child["parent"]:
        raise ValueError
