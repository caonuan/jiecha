"""本地工作台「效果体检与双盲投票」后端入口。

严格约束：
- 绝不导入或读取 group-profiles.sqlite3 / owner-profile.sqlite3；
- 仅输出脱敏聚合统计、沙盒双盲对局与用户主动脱敏收录的翻车回归题；
- 双盲对局在投票揭晓前严禁向前端泄露左右映射、版本名与裁判结果。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import random
import re
import secrets
import sys
import time

from .. import settings, tracking
from . import social_arena, social_cases, telemetry

HOME = settings.HOME
CST = timezone(timedelta(hours=8))
_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_LIVE_ID_RE = re.compile(r"^LIVE-[0-9]{1,6}$")
_ALLOWED_DAYS = (1, 3, 7, 30)

PARAMS = {
    "eval_telemetry": {"days"},
    "eval_battles": set(),
    "eval_battle_detail": {"id", "reveal", "reblind"},
    "eval_battle_vote": {"id", "votes"},
    "eval_capture": {"run_id", "title", "note", "dimension", "no_buzzkill"},
    "eval_failures": set(),
    "eval_failure_delete": {"id"},
}


def _check_params(action: str, data: dict) -> None:
    if action not in PARAMS or not isinstance(data, dict):
        raise ValueError("invalid_action")
    extra = set(data) - PARAMS[action]
    if extra:
        raise ValueError("unexpected_params")


def _arena_dir(home: Path) -> Path:
    return Path(home) / "eval-arena"


def _failures_path(home: Path) -> Path:
    return Path(home) / "live-failures.jsonl"


def _safe_battle_dir(home: Path, battle_id: object) -> Path:
    if not isinstance(battle_id, str) or not _ID_RE.match(battle_id) or battle_id in (".", ".."):
        raise ValueError("invalid_battle_id")
    root = _arena_dir(home).resolve()
    target = (root / battle_id).resolve()
    if target.parent != root or not target.is_dir() or target.is_symlink():
        raise FileNotFoundError("battle_not_found")
    if not (target / "battle.json").is_file():
        raise FileNotFoundError("battle_not_found")
    return target


def _active_seed(battle_dir: Path, battle: dict, *, reset: bool = False) -> int:
    seed_file = battle_dir / "reblind_seed.json"
    if reset:
        new_seed = secrets.randbelow(2**31 - 1) + 1
        lock_path = battle_dir / ".vote.lock"
        with lock_path.open("a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            _atomic_write_json(seed_file, {"seed": new_seed})
        return new_seed
    if seed_file.is_file() and not seed_file.is_symlink():
        try:
            obj = json.loads(seed_file.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and type(obj.get("seed")) is int:
                return obj["seed"]
        except ValueError:
            pass
    return int(battle.get("seed") or 0)


def _card_sides(battle: dict, *, seed: int | None = None) -> dict[str, tuple[str, str]]:
    """根据对局 seed 稳定生成每题左右映射（left_side, right_side），支持 reblind 重新洗牌。"""
    rng = random.Random(int(battle.get("seed") or 0) if seed is None else int(seed))
    sides: dict[str, tuple[str, str]] = {}
    for entry in battle.get("cases") or []:
        cid = str(entry["id"])
        flip = rng.choice([True, False])
        sides[cid] = ("B", "A") if flip else ("A", "B")
    return sides


def _load_battle_pairs(home: Path, battle_dir: Path, battle: dict) -> dict[str, dict[str, list[dict]]]:
    pairs_file = battle_dir / "pairs.json"
    if pairs_file.is_file() and not pairs_file.is_symlink():
        return json.loads(pairs_file.read_text(encoding="utf-8"))
    arena_root = _arena_dir(home).resolve()
    dir_a = Path(battle["dir_a"]).resolve()
    dir_b = Path(battle["dir_b"]).resolve()
    if not (dir_a.is_relative_to(arena_root) and dir_b.is_relative_to(arena_root)):
        raise PermissionError("battle_dir_out_of_scope")
    _, items_a = social_arena._load_run_dir(dir_a)
    _, items_b = social_arena._load_run_dir(dir_b)
    out: dict[str, dict[str, list[dict]]] = {}
    for entry in battle.get("cases") or []:
        cid = entry["id"]
        if cid in items_a and cid in items_b:
            out[cid] = {
                "a": _sanitize_turns(items_a[cid].get("turns") or []),
                "b": _sanitize_turns(items_b[cid].get("turns") or []),
            }
    return out


def _sanitize_turns(turns: list[dict]) -> list[dict]:
    return [
        dict(
            sender=str(t.get("sender") or "群友"),
            question=str(t.get("question") or ""),
            cited=list(t["cited"]) if t.get("cited") else None,
            quote=str(t.get("quote") or ""),
            reply=str(t.get("reply") or ""),
        )
        for t in turns
    ]


def _load_human_votes(battle_dir: Path) -> dict | None:
    p = battle_dir / "human_votes.json"
    if not p.is_file() or p.is_symlink():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("voted") else None
    except ValueError:
        return None


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_failures_raw(home: Path) -> list[dict]:
    path = _failures_path(home)
    if not path.is_file() or path.is_symlink():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("id"):
                out.append(obj)
        except ValueError:
            continue
    return out


def _do_telemetry(home: Path, data: dict) -> dict:
    days_raw = data.get("days", 3)
    if type(days_raw) is not int or days_raw not in _ALLOWED_DAYS:
        raise ValueError("invalid_days")
    since = time.time() - days_raw * 86400
    runs = telemetry._load_desktop_runs(home, since)
    archive_db = telemetry._open_archive(home)
    try:
        metrics = telemetry.summarize_runs(runs, archive_db=archive_db)
    finally:
        if archive_db is not None:
            archive_db.close()
    knowledge = telemetry.knowledge_coverage(home)
    arena = _arena_dir(home)
    battles_count = 0
    if arena.is_dir() and not arena.is_symlink():
        for child in arena.iterdir():
            if child.is_dir() and not child.is_symlink() and _ID_RE.match(child.name) and (child / "battle.json").is_file():
                battles_count += 1
    return dict(
        window_days=days_raw,
        generated_at=datetime.now(CST).isoformat(timespec="seconds"),
        metrics=metrics,
        knowledge=knowledge,
        live_failures_count=len(_read_failures_raw(home)),
        battles_count=battles_count,
        dimensions=dict(social_cases.SOCIAL_DIMENSIONS),
    )


def _battle_created_at(battle_dir: Path, battle: dict) -> str:
    ts = battle.get("created_at") or (battle.get("summary_b") or {}).get("timestamp")
    if isinstance(ts, str) and ts:
        return ts
    return datetime.fromtimestamp(battle_dir.stat().st_mtime, CST).isoformat(timespec="seconds")


def _do_battles(home: Path) -> dict:
    arena = _arena_dir(home)
    items = []
    if arena.is_dir() and not arena.is_symlink():
        for child in arena.iterdir():
            if not child.is_dir() or child.is_symlink() or not _ID_RE.match(child.name):
                continue
            bf = child / "battle.json"
            if not bf.is_file() or bf.is_symlink():
                continue
            try:
                battle = json.loads(bf.read_text(encoding="utf-8"))
            except ValueError:
                continue
            human = _load_human_votes(child)
            created_at = _battle_created_at(child, battle)
            cases_count = len(battle.get("cases") or [])
            title = str(battle.get("title") or f"{battle.get('label_a', '版本A')} 对比 {battle.get('label_b', '版本B')}")
            item = dict(
                id=child.name,
                title=title,
                created_at=created_at,
                cases_count=cases_count,
                voted=bool(human),
            )
            if human:
                item["human_wins_b"] = human.get("wins_b", 0)
                item["human_wins_a"] = human.get("wins_a", 0)
                item["human_ties"] = human.get("ties", 0)
                item["human_net_win_rate"] = human.get("human_net_win_rate", 0.0)
                item["label_a"] = battle.get("label_a", "旧版")
                item["label_b"] = battle.get("label_b", "新版")
            items.append(item)
    items.sort(key=lambda x: (x["created_at"], x["id"]), reverse=True)
    return dict(battles=items)


def _build_battle_detail(home: Path, battle_dir: Path, battle: dict, *, reveal: bool = False, reblind: bool = False) -> dict:
    human = _load_human_votes(battle_dir)
    revealed = (not reblind) and (bool(human) or bool(reveal))
    pairs = _load_battle_pairs(home, battle_dir, battle)
    seed = _active_seed(battle_dir, battle, reset=reblind)
    sides = _card_sides(battle, seed=seed)
    label_a = str(battle.get("label_a") or "旧版")
    label_b = str(battle.get("label_b") or "新版")

    human_map: dict[str, dict] = {}
    if human and isinstance(human.get("votes"), list):
        for v in human["votes"]:
            if isinstance(v, dict) and v.get("id"):
                human_map[str(v["id"])] = v

    cards = []
    for entry in battle.get("cases") or []:
        cid = str(entry["id"])
        pair = pairs.get(cid)
        if not pair:
            continue
        left_side, right_side = sides[cid]
        left_turns = pair["b"] if left_side == "B" else pair["a"]
        right_turns = pair["a"] if left_side == "B" else pair["b"]
        dim_key = entry.get("dimension", "")
        dim_label = "历史群聊回放" if dim_key == "live_replay" else social_cases.SOCIAL_DIMENSIONS.get(dim_key, dim_key)
        card = dict(
            id=cid,
            dimension=dim_key,
            dimension_label=dim_label,
            title=entry.get("title", cid),
            rubric=entry.get("rubric", ""),
            group_title=str(pair.get("group_title") or ""),
            happened_at=str(pair.get("happened_at") or ""),
            context=pair.get("context") or [],
            left_turns=left_turns,
            right_turns=right_turns,
        )
        if revealed:
            card["left_side"] = left_side
            card["right_side"] = right_side
            card["left_label"] = label_b if left_side == "B" else label_a
            card["right_label"] = label_b if right_side == "B" else label_a
            w = entry.get("winner", "TIE")
            card["llm_winner"] = w
            card["llm_winner_label"] = label_b if w == "B" else (label_a if w == "A" else "平局")
            card["llm_consistent"] = bool(entry.get("consistent"))
            card["llm_reason"] = str(entry.get("reason") or "")
            if cid in human_map:
                hv = human_map[cid]
                ch = hv.get("choice", "TIE")
                card["human_choice"] = ch
                card["human_choice_label"] = label_b if ch == "B" else (label_a if ch == "A" else "差不多")
                card["human_pick"] = "L" if ch == left_side else ("R" if ch == right_side else "TIE")
        cards.append(card)

    res = dict(
        id=battle_dir.name,
        source=str(battle.get("source") or "sandbox"),
        title=str(battle.get("title") or f"{label_a} 对比 {label_b}"),
        created_at=_battle_created_at(battle_dir, battle),
        cases_count=len(cards),
        revealed=revealed,
        voted=bool(human),
        cards=cards,
    )
    if revealed:
        res.update(
            label_a=label_a,
            label_b=label_b,
            verdict=battle.get("verdict", "TIE_OR_MIXED"),
            wins_a=battle.get("wins_a", 0),
            wins_b=battle.get("wins_b", 0),
            ties=battle.get("ties", 0),
            net_win_rate=battle.get("net_win_rate", 0.0),
            consistency_rate=battle.get("consistency_rate", 0.0),
            summary_a=battle.get("summary_a") or {},
            summary_b=battle.get("summary_b") or {},
            human=human,
        )
    return res


def _do_battle_detail(home: Path, data: dict) -> dict:
    battle_dir = _safe_battle_dir(home, data.get("id"))
    battle = json.loads((battle_dir / "battle.json").read_text(encoding="utf-8"))
    reveal = data.get("reveal", False)
    reblind = data.get("reblind", False)
    if type(reveal) is not bool or type(reblind) is not bool:
        raise ValueError("invalid_bool")
    return _build_battle_detail(home, battle_dir, battle, reveal=reveal, reblind=reblind)


def _do_battle_vote(home: Path, data: dict) -> dict:
    battle_dir = _safe_battle_dir(home, data.get("id"))
    battle = json.loads((battle_dir / "battle.json").read_text(encoding="utf-8"))
    raw_votes = data.get("votes")
    if not isinstance(raw_votes, dict) or not raw_votes or len(raw_votes) > 100:
        raise ValueError("invalid_votes")

    lock_path = battle_dir / ".vote.lock"
    with lock_path.open("a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        sides = _card_sides(battle, seed=_active_seed(battle_dir, battle))
        case_map = {str(c["id"]): c for c in (battle.get("cases") or [])}
        votes = []
        for cid, pick in raw_votes.items():
            if cid not in case_map or pick not in ("L", "R", "TIE"):
                raise ValueError("invalid_vote_entry")
            left_side, right_side = sides[cid]
            mapped = left_side if pick == "L" else (right_side if pick == "R" else "TIE")
            entry = case_map[cid]
            consistent = bool(entry.get("consistent", True)) and entry.get("reason") != "parse_error"
            votes.append(dict(
                id=cid,
                pick=pick,
                choice=mapped,
                llm_winner=entry.get("winner", "TIE"),
                consistent=consistent,
            ))

        win_b = sum(1 for v in votes if v["choice"] == "B")
        win_a = sum(1 for v in votes if v["choice"] == "A")
        ties = sum(1 for v in votes if v["choice"] == "TIE")
        comparable = [v for v in votes if v["consistent"]]
        agree = sum(1 for v in comparable if v["choice"] == v["llm_winner"])
        report = dict(
            label_a=battle.get("label_a", "旧版"),
            label_b=battle.get("label_b", "新版"),
            voted=len(votes),
            wins_b=win_b,
            wins_a=win_a,
            ties=ties,
            human_net_win_rate=round((win_b - win_a) / len(votes) * 100.0, 1),
            human_llm_agreement=round(agree / len(comparable) * 100.0, 1) if comparable else 0.0,
            voted_at=datetime.now(CST).isoformat(timespec="seconds"),
            votes=votes,
        )
        _atomic_write_json(battle_dir / "human_votes.json", report)
    return _build_battle_detail(home, battle_dir, battle, reveal=True)


def _do_capture(home: Path, data: dict) -> dict:
    run_id = data.get("run_id")
    title = data.get("title")
    note = data.get("note")
    dim = data.get("dimension") or "banter_wit"
    no_buzzkill = data.get("no_buzzkill", False)
    if type(no_buzzkill) is not bool:
        raise ValueError("invalid_bool")
    if not isinstance(run_id, str) or not (1 <= len(run_id.strip()) <= 80):
        raise ValueError("invalid_run_id")
    if not isinstance(title, str) or not (1 <= len(title.strip()) <= 60):
        raise ValueError("invalid_title")
    if not isinstance(note, str) or not (1 <= len(note.strip()) <= 200):
        raise ValueError("invalid_note")
    if not isinstance(dim, str) or dim not in social_cases.SOCIAL_DIMENSIONS:
        raise ValueError("invalid_dimension")
    obj = telemetry.capture_failure(
        home, run_id.strip(),
        title=title.strip(),
        note=note.strip(),
        dimension=dim,
        out_path=_failures_path(home),
        expect_no_buzzkill=no_buzzkill,
    )
    obj["dimension_label"] = social_cases.SOCIAL_DIMENSIONS.get(obj["dimension"], obj["dimension"])
    return obj


def _do_failures(home: Path) -> dict:
    items = _read_failures_raw(home)
    out = []
    for obj in reversed(items):
        dim = obj.get("dimension") or "banter_wit"
        turns = obj.get("turns") or []
        q = turns[0].get("question", "") if turns and isinstance(turns[0], dict) else ""
        out.append(dict(
            id=str(obj.get("id")),
            title=str(obj.get("title") or ""),
            rubric=str(obj.get("rubric") or ""),
            dimension=dim,
            dimension_label=social_cases.SOCIAL_DIMENSIONS.get(dim, dim),
            question=str(q),
            bad_reply=str(obj.get("bad_reply") or ""),
            expect_no_buzzkill=bool(obj.get("expect_no_buzzkill")),
            captured_at=str(obj.get("captured_at") or ""),
        ))
    return dict(items=out, dimensions=dict(social_cases.SOCIAL_DIMENSIONS))


def _do_failure_delete(home: Path, data: dict) -> dict:
    fid = data.get("id")
    if not isinstance(fid, str) or not _LIVE_ID_RE.match(fid):
        raise ValueError("invalid_failure_id")
    path = _failures_path(home)
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        items = _read_failures_raw(home)
        kept = [obj for obj in items if str(obj.get("id")) != fid]
        if len(kept) == len(items):
            raise FileNotFoundError("failure_not_found")
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                for obj in kept:
                    fp.write(json.dumps(obj, ensure_ascii=False) + "\n")
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    return dict(removed=True, id=fid, remaining=len(kept))


def execute(home: Path, action: str, data: dict) -> dict:
    home = Path(home)
    if home.is_symlink() or not home.is_dir() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise PermissionError("invalid_home")
    _check_params(action, data)
    if action == "eval_telemetry":
        return _do_telemetry(home, data)
    if action == "eval_battles":
        return _do_battles(home)
    if action == "eval_battle_detail":
        return _do_battle_detail(home, data)
    if action == "eval_battle_vote":
        return _do_battle_vote(home, data)
    if action == "eval_capture":
        return _do_capture(home, data)
    if action == "eval_failures":
        return _do_failures(home)
    if action == "eval_failure_delete":
        return _do_failure_delete(home, data)
    raise ValueError("unknown_action")


def main() -> None:
    os.umask(0o077)
    try:
        action = sys.argv[1]
        out = dict(code=200, result=execute(HOME, action, json.load(sys.stdin)))
    except PermissionError:
        out = dict(code=403, message="无权访问效果体检目录")
    except FileNotFoundError:
        out = dict(code=404, message="未找到对应的对比记录或题目")
    except (ValueError, TypeError):
        out = dict(code=400, message="请检查输入参数后重试")
    except Exception as exc:
        info = tracking.failure(exc)
        out = dict(
            code=503,
            message="效果体检服务暂不可用，请稍后重试",
            _diag=dict(error_type=info["error_type"], stage=info["stage"]),
        )
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
