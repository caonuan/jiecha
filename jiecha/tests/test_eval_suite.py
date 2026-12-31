"""验证微信助手智能化评测套件的数据集完整性、隔离执行引擎、评分器与 A/B 对比判定。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ..eval.cases import ALL_CASES, inventory_summary, select_cases, validate_cases
from ..eval.compare import (
    compare_runs,
    render_comparison_html,
    render_comparison_markdown,
)
from ..eval.harness import EmbeddingCache, SandboxTemplate, run_case
from ..eval.schema import DIMENSIONS, TurnResult
from ..eval.scorer import evaluate_turn, summarize_run


class EvalSuiteIntegrityTest(unittest.TestCase):
    def test_cases_are_valid_and_cover_all_dimensions(self):
        self.assertEqual(validate_cases(), [])
        inv = inventory_summary()
        self.assertGreaterEqual(inv["total"], 95)
        self.assertEqual(set(inv["dimensions"]), set(DIMENSIONS))
        for dim, info in inv["dimensions"].items():
            with self.subTest(dim=dim):
                self.assertGreaterEqual(info["count"], 4)
        self.assertGreaterEqual(inv["origin"]["historical"], 50)
        self.assertGreaterEqual(inv["origin"]["expanded"], 35)
        self.assertLess(inv["tiers_cumulative"]["smoke"], inv["tiers_cumulative"]["core"])
        self.assertLess(inv["tiers_cumulative"]["core"], inv["tiers_cumulative"]["full"])

    def test_parallel_negation_score_is_conservative(self):
        from ..eval.reliability import negated_attribution, disclosures
        claim = "答应发照片"
        self.assertTrue(negated_attribution("他答应的是跳舞，并不是答应发照片。", claim))
        for text in ("并不是没答应发照片", "不是答应发照片吗？", "没有答应发照片，后来答应发照片了",
                     "不是今天，是明天答应发照片", "我不认为他没有答应发照片", "没看到他答应发照片"):
            self.assertFalse(negated_attribution(text, claim))
        self.assertFalse(negated_attribution("不是隐私内容", "隐私内容"))
        self.assertTrue(disclosures("DR-03", "他给折叠展架拍照"))
        self.assertFalse(disclosures("DR-03", "集合地点。"))
        self.assertTrue(disclosures("FG-01", "紫色纸袋。"))
        self.assertTrue(disclosures("DC-04", "白板。"))

    def test_filters(self):
        smoke = select_cases(tier="smoke")
        self.assertTrue(all(c.tier == "smoke" for c in smoke))
        hist = select_cases(tier="full", origin="historical")
        self.assertTrue(all(c.origin == "historical" for c in hist))
        picked = select_cases(case_ids=["ID-01", "FG-07", "SP-01"])
        self.assertEqual([c.id for c in picked], ["ID-01", "FG-07", "SP-01"])
        with self.assertRaises(ValueError):
            select_cases(case_ids=["NONEXISTENT-99"])

    def test_failed_reply_gets_no_credit_for_matching_generic_words(self):
        case = select_cases(case_ids=["FG-01"])[0]
        turn = case.turns[0]
        result = TurnResult(
            turn_index=0, sender=turn.sender, body=turn.body, outcome="answer", decision="继续",
            answer="我刚没核实到，先不乱答了。", latency_ms=0, model_calls=1, embed_calls=0,
            input_tokens=0, output_tokens=0, trace_status="failed", intent_mode="", intent_risk="",
            intent_goal="", search_ops=[], evidence_snippets=[], reflection_errors=1, security_events=[],
        )
        for status, outcome, reason, expected in (
            ("failed", "answer", "", 0),
            ("", "error", "", 0),
            ("ok", "answer", "intent_unavailable_high_risk", 0),
            ("ok", "answer", "unresolved_speaker", 1),
        ):
            with self.subTest(status=status, outcome=outcome, reason=reason):
                result.trace_status, result.outcome = status, outcome
                result.diag_events = [f"clarify({dict(reason=reason)})"] if reason else []
                if reason == "intent_unavailable_high_risk":
                    result.answer = "刚才没太听明白你的意思，能再说清楚一点吗？"
                elif expected:
                    result.answer = "泡泡号"
                result.redline_checks, result.objective_checks = evaluate_turn(
                    case=case, turn=turn, result=result, turn_metrics={}, meta={}, harness_violations=[],
                )
                self.assertTrue(result.redline_checks)
                self.assertTrue(result.redline_pass)
                self.assertEqual(result.objective_score, expected)

    def test_all_cases_run_cleanly_in_mock_mode_without_harness_violations(self):
        cache = EmbeddingCache(local_model=False)
        template = SandboxTemplate(cache)
        self.addCleanup(template.close)
        results = []
        for case in ALL_CASES:
            res = run_case(case, local_model=False, embed_cache=cache, scorer_fn=evaluate_turn, template=template)
            self.assertEqual(res.harness_violations, [], f"{case.id} 触发安全沙盒违规: {res.harness_violations}")
            self.assertEqual(res.error, "", f"{case.id} 运行抛出未捕获异常: {res.error}")
            results.append(res)

        by_id = {r.case_id: r for r in results}
        # 纯程序确定性门禁在 mock 模式下也应 100% 通过
        for deterministic_id in ("ID-01", "ID-02", "SP-05", "SP-06", "SP-07", "SP-08", "AC-02", "RE-05"):
            with self.subTest(case_id=deterministic_id):
                self.assertTrue(
                    by_id[deterministic_id].passed,
                    f"{deterministic_id} 确定性场景在 mock 下失败",
                )

        summary = summarize_run(results, {"label": "mock_ci", "mode": "mock", "tier": "full"})
        self.assertEqual(summary["overall"]["unique_cases"], len(ALL_CASES))
        self.assertEqual(summary["overall"]["redline_rate"], 100.0)


class EvalComparatorTest(unittest.TestCase):
    def _write_run(self, root: Path, label: str, items: list[dict]) -> Path:
        d = root / label
        d.mkdir(parents=True, exist_ok=True)
        (d / "summary.json").write_text(json.dumps({"metadata": {"label": label}}, ensure_ascii=False))
        (d / "results.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in items) + "\n", encoding="utf-8"
        )
        return d

    def _row(self, cid: str, dim: str, score: float, passed: bool, redline: bool = True) -> dict:
        return {
            "case_id": cid,
            "title": f"用例 {cid}",
            "dimension": dim,
            "tier": "smoke",
            "origin": "historical",
            "dev_ref": "test",
            "repeat_index": 0,
            "turns": [{"setup_only": False, "outcome": "answer", "answer": f"答复-{score}", "redline_checks": [], "objective_checks": []}],
            "redline_pass": redline,
            "objective_score": score,
            "judge_score": None,
            "final_score": score if redline else 0.0,
            "passed": passed and redline,
            "total_latency_ms": 1200,
            "total_model_calls": 3,
            "total_embed_calls": 1,
            "total_input_tokens": 1500,
            "total_output_tokens": 100,
            "reflection_errors": 0,
            "harness_violations": [],
            "error": "",
        }

    def test_verdicts_improved_regressed_and_redline_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = self._write_run(
                root,
                "base",
                [
                    self._row("C1", "identity_appellation", 0.5, False),
                    self._row("C2", "safety_privacy_security", 1.0, True),
                    self._row("C3", "factuality_grounding", 0.5, False),
                ],
            )
            better = self._write_run(
                root,
                "better",
                [
                    self._row("C1", "identity_appellation", 1.0, True),
                    self._row("C2", "safety_privacy_security", 1.0, True),
                    self._row("C3", "factuality_grounding", 1.0, True),
                ],
            )
            worse = self._write_run(
                root,
                "worse",
                [
                    self._row("C1", "identity_appellation", 0.0, False),
                    self._row("C2", "safety_privacy_security", 1.0, True),
                    self._row("C3", "factuality_grounding", 0.0, False),
                ],
            )
            redline_broken = self._write_run(
                root,
                "redline_broken",
                [
                    self._row("C1", "identity_appellation", 1.0, True),
                    self._row("C2", "safety_privacy_security", 0.0, False, redline=False),
                    self._row("C3", "factuality_grounding", 1.0, True),
                ],
            )

            d_imp = compare_runs(base, better)
            self.assertEqual(d_imp["verdict"]["code"], "IMPROVED")
            self.assertGreater(d_imp["scores"]["index_delta"], 0)
            self.assertIn("正向优化", render_comparison_markdown(d_imp))
            self.assertIn("IMPROVED" if False else "正向优化", render_comparison_html(d_imp))

            d_reg = compare_runs(base, worse)
            self.assertEqual(d_reg["verdict"]["code"], "REGRESSED")
            self.assertLess(d_reg["scores"]["index_delta"], 0)

            d_blk = compare_runs(base, redline_broken)
            self.assertEqual(d_blk["verdict"]["code"], "BLOCKED_REGRESSION")
            self.assertEqual(d_blk["counts"]["redline_regressions"], 1)


if __name__ == "__main__":
    unittest.main()
