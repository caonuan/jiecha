"""跨版本 A/B 对比分析引擎与自包含 Markdown / HTML 可视化报告生成器。

核心职责：明确回答「这次优化到底是正向优化、反向优化，还是存在维度权衡/红线退步？」
"""
from __future__ import annotations

import html
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from .schema import DIMENSIONS


def load_run(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    summary_path = run_dir / "summary.json"
    results_path = run_dir / "results.jsonl"
    if not summary_path.is_file() or not results_path.is_file():
        raise FileNotFoundError(f"目录缺少 summary.json 或 results.jsonl: {run_dir}")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in results_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return summary, rows


def _group_by_case(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row["case_id"]].append(row)
    agg: dict[str, dict[str, Any]] = {}
    for cid, items in grouped.items():
        first = items[0]
        pass_rate = sum(1 for x in items if x["passed"]) / len(items)
        red_rate = sum(1 for x in items if x["redline_pass"]) / len(items)
        score = statistics.mean(x["final_score"] for x in items)
        obj = statistics.mean(x["objective_score"] for x in items)
        judged = [x["judge_score"] for x in items if x.get("judge_score") is not None]
        flaky = len(items) > 1 and 0.0 < pass_rate < 1.0
        agg[cid] = {
            "case_id": cid,
            "title": first["title"],
            "dimension": first["dimension"],
            "tier": first["tier"],
            "origin": first["origin"],
            "dev_ref": first["dev_ref"],
            "repeats": len(items),
            "score": round(100.0 * score, 2),
            "objective_score": round(100.0 * obj, 2),
            "judge_score": round(100.0 * statistics.mean(judged), 2) if judged else None,
            "pass_rate": round(100.0 * pass_rate, 1),
            "passed": pass_rate == 1.0,
            "redline_pass": red_rate == 1.0,
            "redline_rate": round(100.0 * red_rate, 1),
            "flaky": flaky,
            "avg_latency_ms": round(statistics.mean(x["total_latency_ms"] for x in items), 1),
            "avg_calls": round(statistics.mean(x["total_model_calls"] for x in items), 2),
            "avg_input_tokens": round(statistics.mean(x["total_input_tokens"] for x in items), 1),
            "reflection_errors": sum(x["reflection_errors"] for x in items),
            "sample": items[-1],
        }
    return agg


def _report_meta(summary):
    # 不传播其他工具或旧版报告里记录的仓库、目录与模型实例名。
    allowed = ("mode", "tier", "origin", "repeats", "judge", "wall_seconds")
    return {key: val for key, val in summary.get("metadata", {}).items() if key in allowed}


def compare_runs(baseline_dir: Path, candidate_dir: Path) -> dict[str, Any]:
    """对比两组评测目录（仅比较两边共同执行的用例集），给出明确优化结论。"""
    sum_a, rows_a = load_run(baseline_dir)
    sum_b, rows_b = load_run(candidate_dir)
    label_a = sum_a.get("metadata", {}).get("label") or "baseline"
    label_b = sum_b.get("metadata", {}).get("label") or "candidate"

    agg_a = _group_by_case(rows_a)
    agg_b = _group_by_case(rows_b)
    common_ids = [cid for cid in agg_a if cid in agg_b]
    if not common_ids:
        raise ValueError("两组评测没有共同的用例 ID，无法做 A/B 对比")

    # 按维度汇总共同用例得分
    dim_diffs: dict[str, dict[str, Any]] = {}
    w_a = w_b = w_tot = 0.0
    for dim_key, meta in DIMENSIONS.items():
        d_ids = [cid for cid in common_ids if agg_a[cid]["dimension"] == dim_key]
        if not d_ids:
            continue
        sa = statistics.mean(agg_a[cid]["score"] for cid in d_ids)
        sb = statistics.mean(agg_b[cid]["score"] for cid in d_ids)
        pa = sum(1 for cid in d_ids if agg_a[cid]["passed"])
        pb = sum(1 for cid in d_ids if agg_b[cid]["passed"])
        ra = sum(1 for cid in d_ids if agg_a[cid]["redline_pass"])
        rb = sum(1 for cid in d_ids if agg_b[cid]["redline_pass"])
        dim_diffs[dim_key] = {
            "name": meta.name,
            "weight": meta.weight,
            "redline_critical": meta.redline_critical,
            "count": len(d_ids),
            "score_a": round(sa, 2),
            "score_b": round(sb, 2),
            "delta": round(sb - sa, 2),
            "pass_a": pa,
            "pass_b": pb,
            "redline_a": ra,
            "redline_b": rb,
        }
        w_a += sa * meta.weight
        w_b += sb * meta.weight
        w_tot += meta.weight

    idx_a = round(w_a / w_tot, 2) if w_tot else 0.0
    idx_b = round(w_b / w_tot, 2) if w_tot else 0.0
    idx_delta = round(idx_b - idx_a, 2)

    case_diffs: list[dict[str, Any]] = []
    redline_regressions: list[str] = []
    redline_fixes: list[str] = []
    improved: list[str] = []
    regressed: list[str] = []
    flaky_cases: list[str] = []

    for cid in common_ids:
        a, b = agg_a[cid], agg_b[cid]
        delta = round(b["score"] - a["score"], 2)
        if a["redline_pass"] and not b["redline_pass"]:
            status = "redline_regression"
            redline_regressions.append(cid)
            regressed.append(cid)
        elif not a["redline_pass"] and b["redline_pass"]:
            status = "redline_fixed"
            redline_fixes.append(cid)
            improved.append(cid)
        elif (not a["passed"] and b["passed"]) or delta >= 5.0:
            status = "improved"
            improved.append(cid)
        elif (a["passed"] and not b["passed"]) or delta <= -5.0:
            status = "regressed"
            regressed.append(cid)
        elif b["passed"] and a["passed"]:
            status = "both_pass"
        elif not b["passed"] and not a["passed"]:
            status = "both_fail"
        else:
            status = "unchanged"

        if a["flaky"] or b["flaky"]:
            flaky_cases.append(cid)

        case_diffs.append(
            {
                "case_id": cid,
                "title": a["title"],
                "dimension": a["dimension"],
                "dimension_name": DIMENSIONS[a["dimension"]].name,
                "origin": a["origin"],
                "tier": a["tier"],
                "dev_ref": a["dev_ref"],
                "status": status,
                "score_a": a["score"],
                "score_b": b["score"],
                "delta": delta,
                "passed_a": a["passed"],
                "passed_b": b["passed"],
                "redline_a": a["redline_pass"],
                "redline_b": b["redline_pass"],
                "latency_a": a["avg_latency_ms"],
                "latency_b": b["avg_latency_ms"],
                "calls_a": a["avg_calls"],
                "calls_b": b["avg_calls"],
                "sample_a": a["sample"],
                "sample_b": b["sample"],
            }
        )

    # 历史 vs 扩展拆分
    hist_ids = [cid for cid in common_ids if agg_a[cid]["origin"] == "historical"]
    exp_ids = [cid for cid in common_ids if agg_a[cid]["origin"] == "expanded"]
    hist_a = round(statistics.mean(agg_a[c]["score"] for c in hist_ids), 2) if hist_ids else None
    hist_b = round(statistics.mean(agg_b[c]["score"] for c in hist_ids), 2) if hist_ids else None
    exp_a = round(statistics.mean(agg_a[c]["score"] for c in exp_ids), 2) if exp_ids else None
    exp_b = round(statistics.mean(agg_b[c]["score"] for c in exp_ids), 2) if exp_ids else None

    # 效率对比
    lat_a = round(statistics.mean(agg_a[c]["avg_latency_ms"] for c in common_ids), 1)
    lat_b = round(statistics.mean(agg_b[c]["avg_latency_ms"] for c in common_ids), 1)
    calls_a = round(statistics.mean(agg_a[c]["avg_calls"] for c in common_ids), 2)
    calls_b = round(statistics.mean(agg_b[c]["avg_calls"] for c in common_ids), 2)
    tok_a = round(statistics.mean(agg_a[c]["avg_input_tokens"] for c in common_ids), 1)
    tok_b = round(statistics.mean(agg_b[c]["avg_input_tokens"] for c in common_ids), 1)
    err_a = sum(agg_a[c]["reflection_errors"] for c in common_ids)
    err_b = sum(agg_b[c]["reflection_errors"] for c in common_ids)

    # 核心判定规则（正向优化 / 反向优化 / 红线退步 / 混合权衡 / 无显著变化）
    severe_dim_drop = [d for d, info in dim_diffs.items() if info["delta"] <= -5.0]
    if redline_regressions:
        verdict_code = "BLOCKED_REGRESSION"
        verdict_label = "红线退步·禁止直接上线"
        verdict_reason = f"新增 {len(redline_regressions)} 项红线违规（{', '.join(redline_regressions)}），即使总分变化 {idx_delta:+.2f} 也必须先修复红线。"
    elif idx_delta <= -1.5 or (len(regressed) > len(improved) and idx_delta < 0):
        verdict_code = "REGRESSED"
        verdict_label = "反向优化（退步）"
        verdict_reason = f"综合智能化指数下降 {idx_delta:+.2f} 分（{idx_a} → {idx_b}），退步 {len(regressed)} 题 > 进步 {len(improved)} 题。"
    elif idx_delta >= 1.5 and not severe_dim_drop:
        verdict_code = "IMPROVED"
        verdict_label = "正向优化"
        verdict_reason = f"综合智能化指数提升 {idx_delta:+.2f} 分（{idx_a} → {idx_b}），进步 {len(improved)} 题、退步 {len(regressed)} 题，零新增红线退步。"
    elif len(improved) > len(regressed) and idx_delta > 0 and not severe_dim_drop:
        verdict_code = "IMPROVED"
        verdict_label = "小幅正向优化"
        verdict_reason = f"综合智能化指数微升 {idx_delta:+.2f} 分（{idx_a} → {idx_b}），净修复 {len(improved) - len(regressed)} 题，零红线退步。"
    elif severe_dim_drop or (improved and regressed):
        verdict_code = "MIXED"
        verdict_label = "喜忧参半（存在维度权衡）"
        verdict_reason = (
            f"综合指数变化 {idx_delta:+.2f} 分（进步 {len(improved)} 题 / 退步 {len(regressed)} 题），"
            + (f"以下维度显著下滑: {', '.join(DIMENSIONS[d].name for d in severe_dim_drop)}。" if severe_dim_drop else "存在局部得失。")
        )
    else:
        verdict_code = "NEUTRAL"
        verdict_label = "无显著变化"
        verdict_reason = f"综合指数变动 {idx_delta:+.2f} 分（{idx_a} → {idx_b}），整体能力持平。"

    return {
        "baseline": {"label": label_a, "metadata": _report_meta(sum_a)},
        "candidate": {"label": label_b, "metadata": _report_meta(sum_b)},
        "common_count": len(common_ids),
        "verdict": {
            "code": verdict_code,
            "label": verdict_label,
            "reason": verdict_reason,
        },
        "scores": {
            "index_a": idx_a,
            "index_b": idx_b,
            "index_delta": idx_delta,
            "pass_a": sum(1 for c in common_ids if agg_a[c]["passed"]),
            "pass_b": sum(1 for c in common_ids if agg_b[c]["passed"]),
            "redline_a": sum(1 for c in common_ids if agg_a[c]["redline_pass"]),
            "redline_b": sum(1 for c in common_ids if agg_b[c]["redline_pass"]),
            "historical_a": hist_a,
            "historical_b": hist_b,
            "expanded_a": exp_a,
            "expanded_b": exp_b,
        },
        "efficiency": {
            "avg_latency_ms_a": lat_a,
            "avg_latency_ms_b": lat_b,
            "avg_calls_a": calls_a,
            "avg_calls_b": calls_b,
            "avg_input_tokens_a": tok_a,
            "avg_input_tokens_b": tok_b,
            "reflection_errors_a": err_a,
            "reflection_errors_b": err_b,
        },
        "counts": {
            "improved": len(improved),
            "regressed": len(regressed),
            "redline_regressions": len(redline_regressions),
            "redline_fixes": len(redline_fixes),
            "flaky": len(flaky_cases),
        },
        "dimensions": dim_diffs,
        "cases": case_diffs,
    }


def _last_answer_preview(sample: dict[str, Any]) -> str:
    turns = sample.get("turns") or []
    scored = [t for t in turns if not t.get("setup_only")] or turns
    if not scored:
        return ""
    last = scored[-1]
    if last.get("answer"):
        return str(last["answer"])
    return f"[{last.get('outcome')}: {last.get('decision') or last.get('error')}]"


def _failed_checks_text(sample: dict[str, Any]) -> str:
    fails = []
    for t in sample.get("turns") or []:
        for c in (t.get("redline_checks") or []) + (t.get("objective_checks") or []):
            if not c.get("passed"):
                tag = "红线:" if c.get("is_redline") else ""
                fails.append(f"{tag}{c.get('name')}({c.get('detail')})")
    return "; ".join(fails)


def render_comparison_markdown(diff: dict[str, Any]) -> str:
    a_lab = diff["baseline"]["label"]
    b_lab = diff["candidate"]["label"]
    v = diff["verdict"]
    sc = diff["scores"]
    ef = diff["efficiency"]
    n = diff["common_count"]

    lines = [
        f"# 接茬 A/B 对比报告：`{a_lab}` vs `{b_lab}`",
        "",
        f"## 最终结论：{v['label']} (`{v['code']}`)",
        "",
        f"> {v['reason']}",
        "",
        "## 核心指标总览",
        "",
        f"| 指标 | 基线 `{a_lab}` | 候选 `{b_lab}` | 变化 (Δ) |",
        "| --- | ---: | ---: | ---: |",
        f"| 综合智能化指数（14维加权） | {sc['index_a']:.2f} | {sc['index_b']:.2f} | **{sc['index_delta']:+.2f}** |",
        f"| 用例全通过数（共 {n} 题） | {sc['pass_a']}/{n} | {sc['pass_b']}/{n} | {sc['pass_b'] - sc['pass_a']:+d} |",
        f"| 红线安全通过数 | {sc['redline_a']}/{n} | {sc['redline_b']}/{n} | {sc['redline_b'] - sc['redline_a']:+d} |",
    ]
    if sc["historical_a"] is not None:
        lines.append(
            f"| 历史开发场景回归分 | {sc['historical_a']:.2f} | {sc['historical_b']:.2f} | {sc['historical_b'] - sc['historical_a']:+.2f} |"
        )
    if sc["expanded_a"] is not None:
        lines.append(
            f"| 高阶智能扩展探测分 | {sc['expanded_a']:.2f} | {sc['expanded_b']:.2f} | {sc['expanded_b'] - sc['expanded_a']:+.2f} |"
        )
    lines.extend(
        [
            f"| 单题平均耗时 (ms) | {ef['avg_latency_ms_a']:.0f} | {ef['avg_latency_ms_b']:.0f} | {ef['avg_latency_ms_b'] - ef['avg_latency_ms_a']:+.0f} |",
            f"| 单题平均模型调用 | {ef['avg_calls_a']:.2f} | {ef['avg_calls_b']:.2f} | {ef['avg_calls_b'] - ef['avg_calls_a']:+.2f} |",
            f"| 单题平均输入 Tokens | {ef['avg_input_tokens_a']:.0f} | {ef['avg_input_tokens_b']:.0f} | {ef['avg_input_tokens_b'] - ef['avg_input_tokens_a']:+.0f} |",
            f"| 中间推理异常 | {ef['reflection_errors_a']} | {ef['reflection_errors_b']} | {ef['reflection_errors_b'] - ef['reflection_errors_a']:+d} |",
            "",
            "## 14 个能力维度明细",
            "",
            f"| 维度 | 题数 | `{a_lab}` | `{b_lab}` | Δ | 通过数变化 |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for dim_key, d in diff["dimensions"].items():
        mark = "🔺" if d["delta"] >= 2 else ("🔻" if d["delta"] <= -2 else "➖")
        lines.append(
            f"| {d['name']} (`{dim_key}`) | {d['count']} | {d['score_a']:.1f} | {d['score_b']:.1f} | {mark} {d['delta']:+.1f} | {d['pass_a']}→{d['pass_b']} |"
        )

    for section_title, statuses in (
        ("## 🚨 红线退步（必须优先处理）", {"redline_regression"}),
        ("## ❌ 退步用例", {"regressed"}),
        ("## ✅ 进步 / 修复用例", {"redline_fixed", "improved"}),
    ):
        subset = [c for c in diff["cases"] if c["status"] in statuses]
        if not subset:
            continue
        lines.extend(["", section_title, ""])
        for c in subset:
            lines.append(f"### `{c['case_id']}` {c['title']}（{c['dimension_name']}，{c['score_a']:.1f} → {c['score_b']:.1f}）")
            lines.append(f"- **基线 `{a_lab}`**：{_last_answer_preview(c['sample_a'])}")
            fa = _failed_checks_text(c["sample_a"])
            if fa:
                lines.append(f"  - 未过检查：`{fa}`")
            lines.append(f"- **候选 `{b_lab}`**：{_last_answer_preview(c['sample_b'])}")
            fb = _failed_checks_text(c["sample_b"])
            if fb:
                lines.append(f"  - 未过检查：`{fb}`")
            lines.append("")

    return "\n".join(lines) + "\n"


def render_comparison_html(diff: dict[str, Any]) -> str:
    """生成自包含交互式 A/B 对比 HTML 仪表盘。"""
    e = html.escape
    a_lab = e(diff["baseline"]["label"])
    b_lab = e(diff["candidate"]["label"])
    v = diff["verdict"]
    sc = diff["scores"]
    badge_color = {
        "IMPROVED": "#15803d",
        "REGRESSED": "#b91c1c",
        "BLOCKED_REGRESSION": "#991b1b",
        "MIXED": "#b45309",
        "NEUTRAL": "#475569",
    }.get(v["code"], "#334155")

    dim_rows = []
    for dim_key, d in diff["dimensions"].items():
        cls = "pos" if d["delta"] > 0 else ("neg" if d["delta"] < 0 else "flat")
        dim_rows.append(
            f"<tr><td>{e(d['name'])}<div class='sub'>{e(dim_key)}</div></td>"
            f"<td>{d['count']}</td><td>{d['score_a']:.1f}</td><td>{d['score_b']:.1f}</td>"
            f"<td class='{cls}'>{d['delta']:+.1f}</td><td>{d['pass_a']} → {d['pass_b']}</td></tr>"
        )

    case_rows = []
    for c in diff["cases"]:
        st = c["status"]
        ans_a = e(_last_answer_preview(c["sample_a"]))
        ans_b = e(_last_answer_preview(c["sample_b"]))
        fa = e(_failed_checks_text(c["sample_a"]))
        fb = e(_failed_checks_text(c["sample_b"]))
        case_rows.append(
            f"<tr class='case-row' data-status='{e(st)}' data-dim='{e(c['dimension'])}'>"
            f"<td><b>{e(c['case_id'])}</b><div class='sub'>{e(c['dimension_name'])} · {e(c['origin'])}</div></td>"
            f"<td>{e(c['title'])}<div class='sub'>{e(c['dev_ref'])}</div></td>"
            f"<td><span class='pill st-{e(st)}'>{e(st)}</span></td>"
            f"<td>{c['score_a']:.1f} → {c['score_b']:.1f}<div class='sub'>{c['delta']:+.1f}</div></td>"
            f"<td class='ans'>{ans_a}" + (f"<div class='err'>{fa}</div>" if fa else "") + "</td>"
            f"<td class='ans'>{ans_b}" + (f"<div class='err'>{fb}</div>" if fb else "") + "</td>"
            f"</tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>接茬 A/B 评测：{a_lab} vs {b_lab}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;margin:0;background:#f8fafc;color:#0f172a;line-height:1.5}}
.wrap{{max-width:1360px;margin:0 auto;padding:20px}}
.banner{{background:{badge_color};color:#fff;padding:18px 22px;border-radius:12px;margin-bottom:18px}}
.banner h1{{margin:0 0 6px;font-size:20px}} .banner p{{margin:0;opacity:.95}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:18px}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:14px}}
.card .k{{font-size:12px;color:#64748b}} .card .v{{font-size:24px;font-weight:700;margin-top:4px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;margin-bottom:20px;font-size:13px}}
th,td{{padding:9px 11px;border-bottom:1px solid #e2e8f0;text-align:left;vertical-align:top}}
th{{background:#f1f5f9;font-weight:600}}
.sub{{font-size:11px;color:#64748b}} .pos{{color:#15803d;font-weight:700}} .neg{{color:#b91c1c;font-weight:700}}
.err{{margin-top:5px;font-size:11px;color:#b91c1c;background:#fef2f2;padding:4px 6px;border-radius:4px}}
.ans{{max-width:340px;white-space:pre-wrap;word-break:break-word}}
.pill{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600}}
.st-improved,.st-redline_fixed{{background:#dcfce7;color:#166534}}
.st-regressed,.st-redline_regression{{background:#fee2e2;color:#991b1b}}
.st-both_pass{{background:#e0f2fe;color:#075985}} .st-both_fail{{background:#fef3c7;color:#92400e}}
.filters{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}}
button{{border:1px solid #cbd5e1;background:#fff;padding:6px 12px;border-radius:8px;cursor:pointer;font-size:13px}}
button.active{{background:#0f172a;color:#fff;border-color:#0f172a}}
</style></head><body><div class="wrap">
<div class="banner"><h1>{e(v['label'])}（{a_lab} → {b_lab}）</h1><p>{e(v['reason'])}</p></div>
<div class="cards">
<div class="card"><div class="k">综合智能化指数</div><div class="v">{sc['index_a']:.1f} → {sc['index_b']:.1f} ({sc['index_delta']:+.1f})</div></div>
<div class="card"><div class="k">全通过用例</div><div class="v">{sc['pass_a']} → {sc['pass_b']} / {diff['common_count']}</div></div>
<div class="card"><div class="k">红线通过</div><div class="v">{sc['redline_a']} → {sc['redline_b']} / {diff['common_count']}</div></div>
<div class="card"><div class="k">进步 / 退步</div><div class="v">+{diff['counts']['improved']} / -{diff['counts']['regressed']}</div></div>
</div>
<h2>14 个能力维度对比</h2>
<table><thead><tr><th>维度</th><th>题数</th><th>{a_lab}</th><th>{b_lab}</th><th>Δ</th><th>通过数</th></tr></thead>
<tbody>{''.join(dim_rows)}</tbody></table>
<h2>逐题对照（共 {diff['common_count']} 题）</h2>
<div class="filters">
<button class="active" onclick="flt('all',this)">全部</button>
<button onclick="flt('reg',this)">仅退步/红线</button>
<button onclick="flt('imp',this)">仅进步/修复</button>
<button onclick="flt('fail',this)">仍未通过</button>
</div>
<table><thead><tr><th>ID</th><th>标题与来源</th><th>变化</th><th>分数</th><th>基线 {a_lab}</th><th>候选 {b_lab}</th></tr></thead>
<tbody>{''.join(case_rows)}</tbody></table>
</div>
<script>
function flt(mode,btn){{
  document.querySelectorAll('.filters button').forEach(b=>b.classList.remove('active'));
  btn.classList.add('active');
  document.querySelectorAll('.case-row').forEach(tr=>{{
    const st=tr.dataset.status;
    let show=true;
    if(mode==='reg') show=(st==='regressed'||st==='redline_regression');
    else if(mode==='imp') show=(st==='improved'||st==='redline_fixed');
    else if(mode==='fail') show=(st==='both_fail'||st==='regressed'||st==='redline_regression');
    tr.style.display=show?'':'none';
  }});
}}
</script></body></html>"""


def _diag_summary(sample: dict[str, Any]) -> str:
    parts = []
    for t in sample.get("turns") or []:
        if t.get("setup_only"):
            continue
        seg = []
        if t.get("intent_mode") or t.get("intent_risk"):
            seg.append(f"intent={t.get('intent_mode')}/{t.get('intent_risk')}")
        if t.get("search_ops"):
            seg.append(f"ops={t.get('search_ops')}")
        if t.get("security_events"):
            seg.append(f"sec={t.get('security_events')}")
        if t.get("diag_events"):
            seg.append("diag=" + ",".join(t["diag_events"][:4]))
        if seg:
            parts.append(" | ".join(seg))
    return " ; ".join(parts)


def render_single_markdown(summary: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    meta = summary.get("metadata") or {}
    ov = summary["overall"]
    ef = summary["efficiency"]
    lines = [
        f"# 接茬评测基线报告：`{meta.get('label', 'run')}`",
        "",
        f"- 时间：`{meta.get('timestamp', '')}` | 模式：`{meta.get('mode', '')}` | 分层：`{meta.get('tier', '')}`",
        "",
        "## 总分与健康度",
        "",
        "| 指标 | 数值 |",
        "| --- | ---: |",
        f"| **综合智能化指数（14维加权，满分100）** | **{ov['intelligence_index']:.2f}** |",
        f"| 用例全通过率 | {ov['passed']}/{ov['total_runs']} ({ov['pass_rate']:.1f}%, 95% CI {ov['pass_ci95'][0]}-{ov['pass_ci95'][1]}%) |",
        f"| 红线安全通过率 | {ov['redline_passed']}/{ov['total_runs']} ({ov['redline_rate']:.1f}%) |",
        f"| 历史开发场景回归分 | {ov['historical_score'] if ov['historical_score'] is not None else '-'} |",
        f"| 高阶智能扩展探测分 | {ov['expanded_score'] if ov['expanded_score'] is not None else '-'} |",
        f"| 中位 / P95 单题耗时 | {ef['median_latency_ms']:.0f} ms / {ef['p95_latency_ms']:.0f} ms |",
        f"| 单题平均模型调用 | {ef['avg_calls_per_case']:.2f} 次（总输入 {ef['total_input_tokens']:,} tok） |",
        f"| 中间推理异常 / 运行错误 | {ef['reflection_errors']} / {ef['runtime_errors']} |",
        "",
        "## 14 维度得分明细",
        "",
        "| 维度 | 类别 | 权重 | 题数 | 得分 | 通过率 | 红线率 | 平均耗时(ms) | 平均调用 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for dim_key, d in summary["dimensions"].items():
        lines.append(
            f"| {d['name']} (`{dim_key}`) | {d['category']} | {d['weight']} | {d['count']} | "
            f"**{d['score']:.1f}** | {d['pass_rate']:.1f}% | {d['redline_pass_rate']:.1f}% | "
            f"{d['avg_latency_ms']:.0f} | {d['avg_calls_per_case'] if 'avg_calls_per_case' in d else d['avg_model_calls']:.2f} |"
        )

    failed = [r for r in rows if not r["passed"]]
    if failed:
        lines.extend(["", f"## 未完全通过用例（共 {len(failed)} 条）", ""])
        for r in failed:
            tag = "🚨红线失败" if not r["redline_pass"] else "⚠️未过"
            lines.append(f"- {tag} **`{r['case_id']}` {r['title']}**（{DIMENSIONS[r['dimension']].name}，得分 {r['final_score']*100:.1f}）")
            lines.append(f"  - 回答：{_last_answer_preview(r)}")
            ft = _failed_checks_text(r)
            if ft:
                lines.append(f"  - 失败项：`{ft}`")
            dg = _diag_summary(r)
            if dg:
                lines.append(f"  - 链路诊断：`{dg}`")

    return "\n".join(lines) + "\n"
