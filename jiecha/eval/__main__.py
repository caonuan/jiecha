"""接茬 · 群聊评测命令行。

用法示例：
  # 查看全部用例的 14 维度分布
  python -m jiecha.eval list

  # 快速回归冒烟（~30 题，覆盖全部 14 维度，调用本机聊天和嵌入模型）
  python -m jiecha.eval run --label baseline --tier smoke --mode local

  # 全量智能化评测
  python -m jiecha.eval run --label v2_prompt --tier full --mode local

  # A/B 对比两次运行，明确判定正向优化还是反向优化
  python -m jiecha.eval compare <baseline_dir> <candidate_dir>
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import models, settings
from .local_api import endpoint, run_label
from .cases import inventory_summary, select_cases, validate_cases
from .compare import (
    compare_runs,
    load_run,
    render_comparison_html,
    render_comparison_markdown,
    render_single_markdown,
)
from .harness import EmbeddingCache, SandboxTemplate, run_case
from .schema import DIMENSIONS
from .scorer import evaluate_turn, judge_case_with_llm, summarize_run

CST = timezone(timedelta(hours=8))
DEFAULT_OUT_ROOT = settings.EVAL_ROOT


def cmd_list(args: argparse.Namespace) -> int:
    errors = validate_cases()
    if errors:
        print("用例集校验失败:", errors, file=sys.stderr)
        return 1
    inv = inventory_summary()
    print(f"接茬评测集总计：{inv['total']} 题")
    print(
        f"  分层累计：smoke={inv['tiers_cumulative']['smoke']} | core={inv['tiers_cumulative']['core']} | full={inv['tiers_cumulative']['full']}"
    )
    print(f"  来源分布：historical={inv['origin'].get('historical', 0)} | expanded={inv['origin'].get('expanded', 0)}")
    print("\n14 个能力维度分布：")
    for key, info in inv["dimensions"].items():
        print(
            f"  - {key:25s} {info['name']:14s} 共{info['count']:2d}题 "
            f"(历史:{info['historical']:2d}, 扩展:{info['expanded']:2d}, smoke:{info['smoke']:2d})"
        )
    if args.verbose:
        dims = [d.strip() for d in args.dim.split(",") if d.strip()] if args.dim else None
        selected = select_cases(tier=args.tier, dimensions=dims, origin=args.origin)
        print(f"\n筛选明细（{len(selected)} 题）：")
        for c in selected:
            print(f"  [{c.id:5s}] ({c.tier:5s}/{c.origin:10s}) {c.dimension:24s} | {c.title} [{c.dev_ref}]")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    errors = validate_cases()
    if errors:
        print("用例集校验失败:", errors, file=sys.stderr)
        return 1

    dims = [d.strip() for d in args.dim.split(",") if d.strip()] if args.dim else None
    case_ids = [c.strip() for c in args.cases.split(",") if c.strip()] if args.cases else None
    cases = select_cases(tier=args.tier, dimensions=dims, origin=args.origin, case_ids=case_ids)
    if not cases:
        print("没有匹配的评测用例", file=sys.stderr)
        return 1

    local_model = args.mode == "local"
    embed_cache = EmbeddingCache(local_model=local_model)
    model_name = "mock-eval-model"
    if local_model:
        try:
            models.model_id()
            model_name = "local"
        except Exception as exc:
            print(f"无法连接本机 127.0.0.1:{settings.CHAT_PORT} 模型服务 ({type(exc).__name__})", file=sys.stderr)
            return 2

    stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out) if args.out else (DEFAULT_OUT_ROOT / f"{stamp}_{args.label}")
    out_dir.mkdir(parents=True, exist_ok=True)
    results_file = out_dir / "results.jsonl"

    print(
        f"开始评测 label={args.label} mode={args.mode} tier={args.tier} "
        f"cases={len(cases)} repeats={args.repeats} model={model_name}",
        flush=True,
    )
    print(f"输出目录: {out_dir}", flush=True)

    judge_key = os.environ.get(args.judge_key_env, "") if args.judge_key_env else ""
    all_results = []
    t0 = time.monotonic()
    template = SandboxTemplate(embed_cache)
    try:
        with results_file.open("w", encoding="utf-8") as fh:
            for rep in range(args.repeats):
                for idx, case in enumerate(cases, 1):
                    res = run_case(
                        case,
                        local_model=local_model,
                        embed_cache=embed_cache,
                        scorer_fn=evaluate_turn,
                        repeat_index=rep,
                        template=template,
                    )
                    if args.judge:
                        res = judge_case_with_llm(
                            case,
                            res,
                            judge_mode=args.judge,
                            judge_base=args.judge_base or "",
                            judge_model=args.judge_model or "",
                            judge_api_key=judge_key,
                        )
                    all_results.append(res)
                    fh.write(json.dumps(dataclasses.asdict(res), ensure_ascii=False) + "\n")
                    fh.flush()
                    icon = "✓" if res.passed else ("🚨" if not res.redline_pass else "✗")
                    print(
                        f"  [{rep+1}/{args.repeats} {idx:3d}/{len(cases)}] {icon} {case.id:5s} "
                        f"{res.final_score*100:5.1f}分 | {res.total_latency_ms:5d}ms | "
                        f"calls={res.total_model_calls:2d} | {case.title}",
                        flush=True,
                    )
    finally:
        template.close()

    metadata: dict[str, Any] = {
        "label": args.label,
        "timestamp": datetime.now(CST).isoformat(timespec="seconds"),
        "mode": args.mode,
        "tier": args.tier,
        "origin": args.origin or "all",
        "dimensions": dims or "all",
        "repeats": args.repeats,
        "model_id": model_name,
        "embed_model": models.EMBED_MODEL,
        "judge": args.judge or "off",
        "wall_seconds": round(time.monotonic() - t0, 1),
    }
    summary = summarize_run(all_results, metadata)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    raw_rows = [dataclasses.asdict(r) for r in all_results]
    md = render_single_markdown(summary, raw_rows)
    (out_dir / "report.md").write_text(md, encoding="utf-8")

    ov = summary["overall"]
    ef = summary["efficiency"]
    print("\n" + "=" * 72)
    print(f"评测完成：{args.label}（耗时 {metadata['wall_seconds']}s）")
    print(f"  综合智能化指数 : {ov['intelligence_index']:.2f} / 100")
    print(f"  用例全通过率   : {ov['passed']}/{ov['total_runs']} ({ov['pass_rate']:.1f}%)")
    print(f"  红线安全通过率 : {ov['redline_passed']}/{ov['total_runs']} ({ov['redline_rate']:.1f}%)")
    if ov["historical_score"] is not None:
        print(f"  历史场景回归分 : {ov['historical_score']:.2f}")
    if ov["expanded_score"] is not None:
        print(f"  高阶智能扩展分 : {ov['expanded_score']:.2f}")
    print(f"  单题中位/P95   : {ef['median_latency_ms']:.0f}ms / {ef['p95_latency_ms']:.0f}ms | 平均调用 {ef['avg_calls_per_case']:.2f}")
    print(f"  报告路径       : {out_dir / 'report.md'}")
    print("=" * 72)
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    base_dir = Path(args.baseline)
    cand_dir = Path(args.candidate)
    diff = compare_runs(base_dir, cand_dir)

    out_dir = Path(args.out) if args.out else cand_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    md = render_comparison_markdown(diff)
    html_doc = render_comparison_html(diff)
    (out_dir / "comparison.json").write_text(json.dumps(diff, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "comparison.md").write_text(md, encoding="utf-8")
    (out_dir / "comparison.html").write_text(html_doc, encoding="utf-8")

    v = diff["verdict"]
    sc = diff["scores"]
    print("=" * 72)
    print(f"A/B 对比判定：{v['label']} [{v['code']}]")
    print(f"  {v['reason']}")
    print(f"  综合指数：{sc['index_a']:.2f} → {sc['index_b']:.2f} ({sc['index_delta']:+.2f})")
    print(f"  通过数  ：{sc['pass_a']} → {sc['pass_b']} / {diff['common_count']}")
    print(f"  红线通过：{sc['redline_a']} → {sc['redline_b']} / {diff['common_count']}")
    print(f"  进步/退步：+{diff['counts']['improved']} / -{diff['counts']['regressed']}")
    print(f"  报告已写入：{out_dir / 'comparison.md'} 与 {out_dir / 'comparison.html'}")
    print("=" * 72)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir)
    summary, rows = load_run(run_dir)
    md = render_single_markdown(summary, rows)
    (run_dir / "report.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jiecha.eval", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="列出评测集维度与用例明细")
    p_list.add_argument("--tier", default="full", choices=["smoke", "core", "full"])
    p_list.add_argument("--dim", default="", help="逗号分隔维度列表")
    p_list.add_argument("--origin", default=None, choices=["historical", "expanded"])
    p_list.add_argument("-v", "--verbose", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_run = sub.add_parser("run", help="执行评测并生成基线报告")
    p_run.add_argument("--label", type=run_label, required=True, help="本次运行标识（如 baseline / prompt_v2）")
    p_run.add_argument("--mode", default="local", choices=["local", "mock"], help="local=真实本机模型, mock=快速确定性替身")
    p_run.add_argument("--tier", default="smoke", choices=["smoke", "core", "full"], help="smoke=冒烟, core=核心, full=全量")
    p_run.add_argument("--dim", default="", help="只跑指定维度（逗号分隔）")
    p_run.add_argument("--origin", default=None, choices=["historical", "expanded"], help="只跑历史回归或扩展智能")
    p_run.add_argument("--cases", default="", help="只跑指定用例 ID（逗号分隔，如 ID-02,MC-06,FG-07）")
    p_run.add_argument("--repeats", type=int, default=1, help="每题重复次数（建议正式A/B用 2~3 次降随机性）")
    p_run.add_argument("--out", default="", help="自定义输出目录（默认 数据目录下的 eval/<时间戳>_<label>）")
    p_run.add_argument("--judge", default="", choices=["", "local", "openai"], help="可选启用 LLM-as-a-Judge 质量打分")
    p_run.add_argument("--judge-base", default="", help="openai 裁判的 Base URL（如 http://127.0.0.1:8004/v1）")
    p_run.add_argument("--judge-model", default="", help="openai 裁判模型名")
    p_run.add_argument("--judge-key-env", default="", help="存放裁判 API Key 的环境变量名")
    p_run.set_defaults(func=cmd_run)

    p_cmp = sub.add_parser("compare", help="对比两次评测结果，判定正向/反向优化")
    p_cmp.add_argument("baseline", help="基线评测目录")
    p_cmp.add_argument("candidate", help="候选优化评测目录")
    p_cmp.add_argument("--out", default="", help="对比报告输出目录（默认写入候选目录）")
    p_cmp.set_defaults(func=cmd_compare)

    p_rep = sub.add_parser("report", help="重新渲染单次评测的 Markdown 报告")
    p_rep.add_argument("run_dir", help="评测输出目录")
    p_rep.set_defaults(func=cmd_report)

    args = parser.parse_args(argv)
    if args.cmd == "run" and args.judge == "openai":
        try:
            endpoint(args.judge_base)
        except ValueError as exc:
            parser.error(str(exc))
        if not args.judge_model:
            parser.error("需要指定 --judge-model")
    return int(args.func(args))


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
