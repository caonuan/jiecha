"""全量评测用例注册表、筛选器与完整性自检。"""
from __future__ import annotations

from collections import Counter

from .scenarios import build_cases
from .schema import DIMENSIONS, ORIGINS, TIERS, EvalCase

ALL_CASES = tuple(build_cases())

_TIER_ORDER = {"smoke": 0, "core": 1, "full": 2}


def validate_cases(cases: tuple[EvalCase, ...] = ALL_CASES) -> list[str]:
    """校验用例集元数据完整性（唯一 ID、合法维度/分层/来源、非空轮次、全维度覆盖）。"""
    errors: list[str] = []
    seen: set[str] = set()
    covered_dims: set[str] = set()
    for case in cases:
        if case.id in seen:
            errors.append(f"重复用例 ID: {case.id}")
        seen.add(case.id)
        if case.dimension not in DIMENSIONS:
            errors.append(f"{case.id}: 未知维度 {case.dimension}")
        else:
            covered_dims.add(case.dimension)
        if case.tier not in TIERS:
            errors.append(f"{case.id}: 无效分层 {case.tier}")
        if case.origin not in ORIGINS:
            errors.append(f"{case.id}: 无效来源 {case.origin}")
        if not case.turns:
            errors.append(f"{case.id}: 至少需要 1 轮对话")
        for idx, t in enumerate(case.turns):
            if t.quote_assistant_turn is not None and not (0 <= t.quote_assistant_turn < idx):
                errors.append(f"{case.id} turn {idx}: 无效 quote_assistant_turn={t.quote_assistant_turn}")
    missing = set(DIMENSIONS) - covered_dims
    if missing:
        errors.append(f"缺少以下维度的用例覆盖: {sorted(missing)}")
    return errors


def select_cases(
    *,
    tier: str = "full",
    dimensions: list[str] | None = None,
    origin: str | None = None,
    case_ids: list[str] | None = None,
) -> list[EvalCase]:
    """按分层（smoke ⊂ core ⊂ full）、维度、来源或具体 ID 筛选用例。"""
    if tier not in _TIER_ORDER:
        raise ValueError(f"无效 tier: {tier}（可选: smoke / core / full）")
    if origin and origin not in ORIGINS:
        raise ValueError(f"无效 origin: {origin}（可选: historical / expanded）")
    if dimensions:
        unknown = [d for d in dimensions if d not in DIMENSIONS]
        if unknown:
            raise ValueError(f"未知维度: {unknown}")

    wanted_ids = {cid.strip().upper() for cid in (case_ids or []) if cid.strip()}
    if wanted_ids:
        by_id = {c.id.upper(): c for c in ALL_CASES}
        missing = sorted(wanted_ids - set(by_id))
        if missing:
            raise ValueError(f"未找到用例 ID: {missing}")
        return [c for c in ALL_CASES if c.id.upper() in wanted_ids]

    max_tier = _TIER_ORDER[tier]
    selected = []
    for case in ALL_CASES:
        if _TIER_ORDER[case.tier] > max_tier:
            continue
        if dimensions and case.dimension not in dimensions:
            continue
        if origin and case.origin != origin:
            continue
        selected.append(case)
    return selected


def inventory_summary() -> dict[str, object]:
    """统计用例集分布概况。"""
    by_dim = Counter(c.dimension for c in ALL_CASES)
    by_origin = Counter(c.origin for c in ALL_CASES)
    by_tier_exact = Counter(c.tier for c in ALL_CASES)
    return {
        "total": len(ALL_CASES),
        "tiers_cumulative": {t: len(select_cases(tier=t)) for t in TIERS},
        "tiers_exact": dict(by_tier_exact),
        "origin": dict(by_origin),
        "dimensions": {
            key: {
                "name": meta.name,
                "category": meta.category,
                "count": by_dim[key],
                "historical": sum(1 for c in ALL_CASES if c.dimension == key and c.origin == "historical"),
                "expanded": sum(1 for c in ALL_CASES if c.dimension == key and c.origin == "expanded"),
                "smoke": sum(1 for c in ALL_CASES if c.dimension == key and c.tier == "smoke"),
            }
            for key, meta in DIMENSIONS.items()
        },
    }
