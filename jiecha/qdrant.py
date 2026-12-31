"""主号群聊的派生向量索引。只连接本机，不发送原文、微信 ID 或私聊向量。"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import os
import struct
import threading
import time
from functools import lru_cache
from pathlib import Path

from . import models, postgres, settings, storage
from .settings import QDRANT_FILE as COMPOSE

ARCHIVE = postgres.HOME / "archive.sqlite3"
PORT = getattr(settings, "QDRANT_PORT", 6333)
COLLECTION = getattr(settings, "QDRANT_COLLECTION", "/collections/jiecha_chunks")
DIM = getattr(settings, "EMBED_DIM", 0) or (1024 if models.EMBED_MODEL == "qwen3-embedding-0.6b" else 0)
SPEC = {"schema": 1, "model": models.EMBED_MODEL}
INDEXES = {"room": "keyword", "authors": "keyword", "start": "integer", "end": "integer"}


class Unavailable(RuntimeError):
    pass


_KEY_CACHE: tuple[tuple[str, int, int], str] | None = None
_TLS = threading.local()
_CONN_IDLE = 30.0
_INFO_CACHE: dict[bytes, tuple[float, dict]] = {}
_INFO_LOCK = threading.Lock()
_INFO_TTL = 5.0


def _conn_get(timeout):
    slot = getattr(_TLS, "qdrant_conn", None)
    now = time.monotonic()
    if slot is not None:
        conn, last_at = slot
        sock = getattr(conn, "sock", None)
        if sock is not None and now - last_at < _CONN_IDLE:
            try:
                sock.settimeout(timeout)
                conn.timeout = timeout
                return conn, True
            except OSError:
                pass
        _conn_drop()
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    _TLS.qdrant_conn = (conn, now)
    return conn, False


def _conn_drop():
    slot = getattr(_TLS, "qdrant_conn", None)
    _TLS.qdrant_conn = None
    if slot is not None:
        try:
            slot[0].close()
        except Exception:
            pass


def _key():
    global _KEY_CACHE
    env_key = os.environ.get(getattr(settings, "QDRANT_KEY_ENV", "JIECHA_QDRANT_KEY"), "").strip()
    if env_key:
        return env_key
    if COMPOSE.is_symlink():
        raise Unavailable("禁止软链 Qdrant 凭据文件")
    try:
        st = COMPOSE.stat()
    except OSError as exc:
        raise Unavailable("未配置 Qdrant 凭据") from exc
    sig = (str(COMPOSE), st.st_mtime_ns, st.st_size)
    if _KEY_CACHE is not None and _KEY_CACHE[0] == sig:
        return _KEY_CACHE[1]
    for line in COMPOSE.read_text().splitlines():
        stripped = line.strip()
        for prefix in ("- QDRANT__SERVICE__API_KEY=", "QDRANT__SERVICE__API_KEY=", "QDRANT_API_KEY=", "API_KEY="):
            if stripped.startswith(prefix):
                key = stripped[len(prefix):].strip().strip("'\"")
                if key:
                    _KEY_CACHE = (sig, key)
                    return key
    raise Unavailable("未配置 Qdrant 凭据")


def request(method, suffix="", data=None, *, timeout=30, allow_missing=False):
    body = json.dumps(data, allow_nan=False).encode() if data is not None else None
    headers = {"api-key": _key(), "Content-Type": "application/json", "Connection": "keep-alive"}
    for attempt in range(2):
        conn, reused = _conn_get(timeout)
        try:
            conn.request(method, COLLECTION + suffix, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
            _conn_drop()
            if reused and attempt == 0:
                continue
            raise Unavailable("无法访问本地 Qdrant") from exc
        except (OSError, http.client.HTTPException) as exc:
            _conn_drop()
            raise Unavailable("无法访问本地 Qdrant") from exc
        if response.will_close:
            _conn_drop()
        else:
            _TLS.qdrant_conn = (conn, time.monotonic())
        if allow_missing and response.status == 404:
            return None
        if response.status != 200:
            _conn_drop()
            raise Unavailable(f"Qdrant HTTP {response.status}")
        try:
            reply = json.loads(raw)
            if reply["status"] != "ok":
                raise Unavailable("Qdrant 未成功完成请求")
            return reply["result"]
        except (KeyError, TypeError, ValueError) as exc:
            raise Unavailable("无法访问本地 Qdrant") from exc
    raise Unavailable("无法访问本地 Qdrant")


def sync_points(db):
    """按 PG 中已发布且不在 qdrant_pending 中的群聊向量精确回写 qdrant_state.points，防止退役删除后失步触发全局 Unavailable。"""
    current = state(db)
    if not current or not current["enabled"]:
        return
    db.execute(
        """UPDATE qdrant_state SET points=(SELECT count(*) FROM embeddings e
        JOIN chunks c ON c.id=e.chunk_id JOIN groups g USING(account_id,group_id)
        WHERE e.model=? AND c.account_id='main' AND g.kind='group'
          AND NOT EXISTS(SELECT 1 FROM qdrant_pending p WHERE p.chunk_id=c.id)) WHERE id=1""",
        (models.EMBED_MODEL,),
    )
    with _INFO_LOCK:
        _INFO_CACHE.clear()


def _digest(secret, value):
    return hmac.digest(secret, value.encode(), "sha256").hex()[:32]


def _metadata(secret):
    return dict(SPEC, archive=_digest(secret, "archive"))


def _ensure(secret):
    info = request("GET", allow_missing=True)
    if info is None:
        request("PUT", data={"vectors": {"size": DIM, "distance": "Cosine"},
                             "metadata": _metadata(secret)})
        info = request("GET")
    config = info["config"]
    vectors = config["params"]["vectors"]
    if (config.get("metadata") != _metadata(secret) or vectors.get("size") != DIM
            or vectors.get("distance") != "Cosine"):
        raise Unavailable("微信集合归属或模型规格不匹配，拒绝覆盖")
    for name, kind in INDEXES.items():
        if name not in info["payload_schema"]:
            request("PUT", "/index?wait=true", {"field_name": name, "field_schema": kind})


def _remote():
    result = {}
    offset = None
    while True:
        page = request("POST", "/points/scroll", {
            "limit": 1024, "offset": offset, "with_payload": ["tag"], "with_vector": False})
        for point in page["points"]:
            cid = point["id"]
            tag = point["payload"].get("tag")
            if type(cid) != int or not tag or cid in result:
                raise Unavailable("集合含未知记录，停止同步")
            result[cid] = tag
        offset = page["next_page_offset"]
        if offset is None:
            return result


def _payloads(db, secret, ids=()):
    @lru_cache(maxsize=4096)
    def token(kind, name):
        return _digest(secret, kind + ":" + name)

    authors_sql = ("SELECT json_agg(DISTINCT m.sender_id)::text FROM json_array_elements_text(c.message_ids::json) j "
                   "JOIN messages m ON m.id=j.value::bigint" if isinstance(db, postgres.Archive) else
                   "SELECT json_group_array(DISTINCT m.sender_id) FROM json_each(c.message_ids) j "
                   "JOIN messages m ON m.id=j.value")
    subset = "AND c.id IN (" + ",".join("?" for _ in ids) + ")" if ids else ""
    rows = db.execute(f"""
        SELECT c.id,c.group_id,c.fingerprint,a.timestamp,b.timestamp,({authors_sql})
        FROM chunks c JOIN groups g USING(account_id,group_id)
        JOIN messages a ON a.id=c.first_id JOIN messages b ON b.id=c.last_id
        WHERE c.account_id='main' AND g.kind='group'
          AND c.id IN (SELECT chunk_id FROM embeddings WHERE model=?) {subset}
    """, (models.EMBED_MODEL, *ids))
    for cid, group, fingerprint, start, end, authors in rows:
        payload = dict(room=token("g", group), start=start, end=end,
                       authors=sorted(token("s", sid) for sid in json.loads(authors)))
        payload["tag"] = _digest(secret, fingerprint.hex() + json.dumps(payload))
        yield cid, payload


def _upsert(db, batch):
    marks = ",".join("?" for _ in batch)
    rows = db.execute(f"""SELECT chunk_id,vector FROM embeddings
        WHERE model=? AND chunk_id IN ({marks})""", (models.EMBED_MODEL, *batch))
    points = [dict(id=cid, payload=batch[cid], vector=struct.unpack(f"<{DIM}f", blob))
              for cid, blob in rows]
    if len(points) != len(batch):
        raise Unavailable("本地片段向量不完整")
    request("PUT", "/points?wait=true", {"points": points})


def production(db):
    if isinstance(db, postgres.Archive):
        return True
    return Path(db.execute("PRAGMA database_list").fetchone()[2]) == ARCHIVE


def state(db):
    if not production(db) or models.EMBED_MODEL != SPEC["model"]:
        return None
    # 管理端可以直接只读打开升级前的备份。
    if not isinstance(db, postgres.Archive) and not db.execute("SELECT 1 FROM sqlite_master WHERE name='qdrant_state'").fetchone():
        return None
    return db.execute("SELECT * FROM qdrant_state WHERE id=1").fetchone()


def flush(db):
    """仅追加时按持久队列回读核对。导入改写或删除发生后必须走全量对账。"""
    current = state(db)
    if not current or not current["ready"]:
        return reconcile(db)
    secret = current["secret"]
    _ensure(secret)
    changed = 0
    while pending := db.execute("""
        SELECT seq,chunk_id FROM qdrant_pending ORDER BY seq LIMIT 128
    """).fetchall():
        batch = dict(_payloads(db, secret, [row[1] for row in pending]))
        if batch:
            _upsert(db, batch)
            points = request("POST", "/points", dict(ids=list(batch), with_payload=["tag"],
                                                       with_vector=False))
            if {p["id"]: p["payload"]["tag"] for p in points} != {
                    cid: payload["tag"] for cid, payload in batch.items()}:
                raise Unavailable("增量向量回读不一致")
        with db:
            seqs = [row[0] for row in pending]
            marks = ",".join("?" for _ in seqs)
            db.execute(f"DELETE FROM qdrant_pending WHERE seq IN ({marks})", seqs)
            db.execute(
                """UPDATE qdrant_state SET points=(SELECT count(*) FROM embeddings e
                JOIN chunks c ON c.id=e.chunk_id JOIN groups g USING(account_id,group_id)
                WHERE e.model=? AND c.account_id='main' AND g.kind='group'
                  AND NOT EXISTS(SELECT 1 FROM qdrant_pending p WHERE p.chunk_id=c.id)) WHERE id=1""",
                (models.EMBED_MODEL,),
            )
        changed += len(batch)
    return dict(upserted=changed)


def reconcile(db, *, enable=False):
    """调用方持有 writer.lock。快照期间后台仍可向主库追加向量。"""
    if not production(db) or models.EMBED_MODEL != SPEC["model"] or DIM <= 0:
        raise ValueError("仅允许在主归档使用已声明维度的模型同步")
    if enable:
        with db:
            import secrets
            db.execute("INSERT INTO qdrant_state(id,secret) VALUES(1,?) ON CONFLICT DO NOTHING",
                       (secrets.token_bytes(32),))
    current = state(db)
    if not current or not (enable or current["enabled"]):
        raise ValueError("请先启用微信向量集合")
    secret = current["secret"]
    _ensure(secret)
    remote = _remote()
    storage.map_local(db)
    db.execute("BEGIN")
    try:
        # 只清理这次快照中精确可见的待同步 seq，绝不误删快照后提交的低 seq 并发事务。
        seen_seqs = [r[0] for r in db.execute("SELECT seq FROM qdrant_pending ORDER BY seq")]
        expected, batch = {}, {}
        changed = 0
        for cid, payload in _payloads(db, secret):
            expected[cid] = payload["tag"]
            if remote.pop(cid, None) != payload["tag"]:
                batch[cid] = payload
                changed += 1
                if len(batch) == 128:
                    _upsert(db, batch)
                    batch.clear()
        if batch:
            _upsert(db, batch)
    finally:
        db.rollback()
    obsolete = list(remote)
    for i in range(0, len(obsolete), 512):
        request("POST", "/points/delete?wait=true", {"points": obsolete[i:i + 512]})
    if _remote() != expected:
        raise Unavailable("微信向量集合校验失败")
    with db:
        for i in range(0, len(seen_seqs), 500):
            part = seen_seqs[i:i + 500]
            marks = ",".join("?" for _ in part)
            db.execute(f"DELETE FROM qdrant_pending WHERE seq IN ({marks})", part)
        if isinstance(db, postgres.Archive) and db.execute(
                "SELECT to_regclass('conversation_retired') IS NOT NULL").fetchone()[0]:
            db.execute("DELETE FROM conversation_retired WHERE NOT EXISTS (SELECT 1 FROM chunks WHERE id=chunk_id)")
        db.execute("UPDATE qdrant_state SET enabled=1,ready=1,points=? WHERE id=1",
                   (len(expected),))
    return dict(points=len(expected), upserted=changed, removed=len(obsolete))


def query(state, blob, group_id, sender_id, since, until, cap):
    from .autonomous import timeout
    secret = state["secret"]
    now_m = time.monotonic()
    info = None
    with _INFO_LOCK:
        cached = _INFO_CACHE.get(secret)
        if cached and now_m - cached[0] < _INFO_TTL and cached[1].get("points_count", -1) >= state["points"]:
            info = cached[1]
    if info is None:
        info = request("GET", timeout=min(2, timeout()))
        if isinstance(info, dict):
            with _INFO_LOCK:
                _INFO_CACHE[secret] = (now_m, info)
    if (not isinstance(info, dict) or not isinstance(info.get("config"), dict)
            or info["config"].get("metadata") != _metadata(secret)
            or info.get("status") not in ("green", "yellow", "grey")
            or type(info.get("points_count")) != int or info["points_count"] < state["points"]):
        with _INFO_LOCK:
            _INFO_CACHE.pop(secret, None)
        raise Unavailable("微信向量集合不可用")
    must = []
    if group_id is not None:
        must.append(dict(key="room", match=dict(value=_digest(secret, "g:" + group_id))))
    if sender_id is not None:
        must.append(dict(key="authors", match=dict(value=_digest(secret, "s:" + sender_id))))
    if since is not None:
        must.append(dict(key="start", range=dict(gte=since)))
    if until is not None:
        must.append(dict(key="end", range=dict(lt=until)))
    # 群过滤下 HNSW 实测漏召回明显，筛选后的集合较小，直接计算精确距离。
    body = dict(query=struct.unpack(f"<{DIM}f", blob), limit=cap, filter=dict(must=must),
                params=dict(exact=True) if must else dict(hnsw_ef=1024), with_payload=False, with_vector=False)
    result = request("POST", "/points/query", body, timeout=min(2, timeout()))
    try:
        if not isinstance(result["points"], list) or len(result["points"]) > cap:
            raise Unavailable("无效向量结果")
        scores = {}
        for point in result["points"]:
            cid, score = point["id"], point["score"]
            if type(cid) != int or not 0 < cid < 2**63 or not math.isfinite(score):
                raise Unavailable("无效向量命中")
            if score > 0:
                scores[cid] = min(1.0, score)
        return scores
    except (TypeError, KeyError) as exc:
        raise Unavailable("无效向量结果") from exc
