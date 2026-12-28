"""Automated regression test executing the full 28-case sanitized Golden Set Eval."""

from __future__ import annotations

import unittest

from evals.run_eval import render_markdown_report, run_eval_suite


class TestEvalSuite(unittest.TestCase):
    def test_golden_set_meets_quality_safety_concurrency_and_cost_targets(self) -> None:
        results = run_eval_suite()
        self.assertEqual(results["dataset_size"], 28)

        summary = results["summary"]
        det = summary["detection"]
        self.assertEqual(det["total_cases"], 20)
        self.assertEqual(det["false_negative_rate"], 0.0)
        self.assertEqual(det["false_positive_rate"], 0.0)
        self.assertEqual(det["exact_case_pass_count"], 20)

        grd = summary["guardrails"]
        self.assertEqual(grd["total_attacks"], 5)
        self.assertEqual(grd["block_rate"], 1.0)

        con = summary["concurrency"]
        self.assertEqual(con["total_scenarios"], 3)
        self.assertEqual(con["consistency_rate"], 1.0)

        bm = summary["benchmark_pure_vs_code_first"]
        self.assertLess(
            bm["code_first_avg_llm_calls"], bm["pure_agent_avg_llm_calls"]
        )
        self.assertGreater(bm["llm_call_reduction_pct"], 50.0)
        self.assertGreater(bm["token_reduction_pct"], 80.0)
        self.assertGreater(bm["cost_reduction_pct"], 75.0)
        self.assertGreater(bm["projected_latency_reduction_pct"], 45.0)

        md = render_markdown_report(results)
        self.assertIn("False Negative Rate", md)
        self.assertIn("Pure ReAct Agent Loop vs. Code-First Hybrid", md)


if __name__ == "__main__":
    unittest.main()
