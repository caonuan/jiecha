"""逐群建立画像，按需补空白。只打印计数，始终跳过手动清空过的画像。"""
import argparse
import json
import os
from collections import Counter

from . import autonomous, models, profile_detail, profiles
from .management import HOME, _catalog, generate_profile


def _fill(home, gid, member, *, nicknames_only=False):
    pid = member["person_id"]
    current = profiles.get(home, gid, pid)
    if current["version"] != member["version"]:
        raise profiles.VersionConflict
    if current["version"] and not current["saved"]:
        return "skipped", 0
    # 读取时会隐藏已失效的 AI 依据，批量补缺不得借机覆盖这些旧值。
    with profiles.group_archive(home, gid) as db:
        sid, _ = profiles._resolve(profiles._roster(db, gid), pid)
    row = profiles._stored(home, gid, sid).get(sid)
    if row:
        raw = profiles._fields(json.loads(row["fields"]))
        raw["nicknames"] = "、".join(profiles._names(raw["nicknames"]).values())
        if raw != current["fields"]:
            return "needs_review", 0
    draft = generate_profile(home, gid, pid)
    if draft["version"] != current["version"]:
        raise profiles.VersionConflict
    fields, evidence = current["fields"], current["evidence"]
    added = 0
    for key, value in draft["fields"].items():
        if nicknames_only and key != "nicknames":
            continue
        if key == "nicknames":
            old, new = profiles._names(fields[key]), profiles._names(value)
            if not old.keys() < new.keys() or not draft["evidence"][key]:
                continue
        elif fields[key] or not value or not draft["evidence"][key]:
            continue
        fields[key] = value
        evidence[key] = draft["evidence"][key]
        added += 1
    if not added:
        return "unchanged", 0
    # 保留人工字段、原有证据和来源，版本校验阻止覆盖生成期间的其他修改。
    source = "manual" if current["source"] == "manual" else "ai"
    profiles.save(home, gid, pid, fields, current["version"], evidence, source=source)
    return "filled" if current["saved"] else "created", added


def _append(home, gid, pid, dry_run):
    # 名单可能在数十秒前取得。遇到同时编辑，基于新版本重做预览，绝不复用旧草稿。
    for attempt in range(2):
        current = profiles.get(home, gid, pid)
        if current["version"] and not current["saved"]:
            return "skipped", 0
        try:
            with autonomous.budget(42):
                count = profiles.append_mentions(home, gid, pid, current["version"], models.complete,
                                                  dry_run=dry_run)
            if not count:
                return "unchanged", 0
            return ("filled" if current["saved"] else "created"), count
        except profiles.VersionConflict:
            if attempt:
                raise


def _needs_detail_refresh(current):
    """存在未锁定且非空的分项字段尚无 points 结构时，判定为仍需补刷。"""
    fixed = set(current["fixed"])
    return any(
        key not in fixed
        and current["fields"].get(key)
        and not any(isinstance(r, dict) and "points" in r for r in current["evidence"].get(key, ()))
        for key in profile_detail.GUIDES
    )


def _refresh(home, gid, pid, *, timeout=180, only_legacy=False):
    # 刷新非锁定的 AI 分项侧写，原样保留身份字段、手填项、昵称状态与备注；复核未完成不覆盖旧值。
    for attempt in range(2):
        current = profiles.get(home, gid, pid)
        if not current["saved"]:
            return "skipped", 0, 0
        if only_legacy and not _needs_detail_refresh(current):
            return "skipped", 0, 0
        if not [k for k in profile_detail.GUIDES if k not in current["fixed"]]:
            return "unchanged", 0, 0
        draft = generate_profile(home, gid, pid, timeout=timeout)
        expected = set(draft.get("detail_expected", ()))
        evaluated = set(draft.get("detail_evaluated", ()))
        incomplete = "detail_expected" in draft and (
            not draft.get("detail_verified") or not (expected <= evaluated)
        )
        if incomplete:
            if attempt == 0:
                continue
            if not draft.get("detail_verified"):
                return "detail_incomplete", 0, 0
        try:
            updated = profiles.refresh_details(home, gid, pid, current["version"], draft)
        except profiles.VersionConflict:
            if attempt == 0:
                continue
            raise
        if not updated:
            return "unchanged", 0, 0
        return ("partial" if incomplete else "refreshed"), updated, len(draft.get("detailed", ()))


def prepare(home, *, fill_missing=False, nicknames_only=False, mentions_only=False, gender_only=False,
            refresh_details=False, only_legacy=False, timeout=180, dry_run=False):
    if dry_run and not (mentions_only or gender_only):
        raise ValueError("试运行仅用于 --mentions-only 或 --gender-only")
    if only_legacy and not refresh_details:
        raise ValueError("--only-legacy 仅用于 --refresh-details")
    counts = Counter()
    for room in _catalog(home):
        gid = room["id"]
        counts["groups"] += 1
        if gender_only:
            counts["filled"] += profiles.fill_gender(home, gid, dry_run=dry_run)
            print(dict(counts), flush=True)
            continue
        for member in profiles.members(home, gid):
            counts["members"] += 1
            if refresh_details:
                if not member["saved"]:
                    counts["skipped"] += 1
                    continue
                try:
                    status, added, detailed_n = _refresh(
                        home, gid, member["person_id"], timeout=timeout, only_legacy=only_legacy
                    )
                    counts[status] += 1
                    counts["fields"] += added
                    counts["detailed_fields"] += detailed_n
                    if status == "detail_incomplete":
                        counts["errors"] += 1
                except Exception as exc:
                    counts[type(exc).__name__] += 1
                    counts["errors"] += 1
                print(dict(counts), flush=True)
                continue
            if member["version"] and (not (fill_missing or nicknames_only or mentions_only) or not member["saved"]):
                counts["skipped"] += 1
                continue
            try:
                if mentions_only:
                    status, count = _append(home, gid, member["person_id"], dry_run)
                    counts["nicknames"] += count
                    added = int(bool(count))
                else:
                    status, added = _fill(home, gid, member, nicknames_only=nicknames_only)
                counts[status] += 1
                counts["fields"] += added
            except Exception as exc:
                counts[type(exc).__name__] += 1
                counts["errors"] += 1
        print(dict(counts), flush=True)
    return counts


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fill-missing", action="store_true", help="已有画像补空白字段和新增称呼")
    mode.add_argument("--nicknames-only", action="store_true", help="只追加新称呼，跳过需人工复核的旧画像")
    mode.add_argument("--mentions-only", action="store_true", help="仅追加单人 @ 复核通过的称呼和证据")
    mode.add_argument("--gender-only", action="store_true", help="只按本群本人自述补现有画像的空白性别")
    mode.add_argument("--refresh-details", action="store_true", help="用新版分项与反串辨伪重跑已有画像的非锁定四项")
    parser.add_argument("--only-legacy", action="store_true", help="配合 --refresh-details 仅刷新尚未含分项依据的旧画像")
    parser.add_argument("--timeout", type=int, default=180, help="配合 --refresh-details 的单人模型预算秒数（默认 180）")
    parser.add_argument("--dry-run", action="store_true", help="配合 --mentions-only 或 --gender-only 预览计数，不写入画像库")
    if prepare(HOME, **vars(parser.parse_args()))["errors"]:
        raise SystemExit(1)
