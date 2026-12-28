"""Tests for clause-level contract chunking and TokenBudgetGate degradation."""

from __future__ import annotations

import unittest

from contract_agent.chunking import ClauseChunker, TokenBudgetGate, estimate_tokens


class TestClauseChunkerAndBudget(unittest.TestCase):
    def test_chinese_and_english_clause_boundary_splitting(self) -> None:
        zh_contract = (
            "本协议由甲乙双方于2026年签署。\n"
            "第一条 定义与解释\n"
            "本协议中各项术语按行业惯例解释。\n"
            "第二条 合同金额与付款\n"
            "合同总金额为人民币100万元，甲方应在收到发票后30日内付款。\n"
            "第三条 违约责任与责任上限\n"
            "双方累计赔偿责任上限为合同总额的100%。\n"
        )
        chunker = ClauseChunker(max_chunk_tokens=400)
        chunks = chunker.chunk_document(doc_role="main_contract", text=zh_contract)
        self.assertEqual(len(chunks), 4)  # preamble + 3 clauses
        self.assertEqual(chunks[0].chunk_id, "preamble")
        self.assertIn("第一条", chunks[1].heading)
        self.assertIn("第二条", chunks[2].heading)
        self.assertEqual(chunks[2].priority, 1)  # payment/amount high-priority
        self.assertEqual(chunks[3].priority, 1)  # liability high-priority

        en_contract = (
            "Article 1 Definitions\n"
            "Terms used herein have standard meanings.\n"
            "Section 2.1 Payment Terms\n"
            "Customer shall pay USD 200,000 within 45 days.\n"
            "Section 3.1 Governing Law\n"
            "This agreement is governed by New York law.\n"
        )
        en_chunks = chunker.chunk_document(doc_role="main_contract", text=en_contract)
        self.assertEqual(len(en_chunks), 3)
        self.assertIn("Article 1", en_chunks[0].heading)
        self.assertIn("Section 2.1", en_chunks[1].heading)
        self.assertEqual(en_chunks[1].priority, 1)
        self.assertEqual(en_chunks[2].priority, 1)

    def test_oversized_clause_splits_on_sentence_boundaries_preserving_heading(
        self,
    ) -> None:
        sentences = [
            f"Sub-clause {i}: The vendor shall maintain operational logs and deliver monthly reports."
            for i in range(1, 25)
        ]
        long_clause = "Article 4 Service Level Obligations\n" + " ".join(sentences)
        chunker = ClauseChunker(max_chunk_tokens=120)
        chunks = chunker.chunk_document(doc_role="main_contract", text=long_clause)

        self.assertGreater(len(chunks), 2)
        for idx, chunk in enumerate(chunks):
            self.assertEqual(chunk.total_parts, len(chunks))
            self.assertEqual(chunk.part_index, idx)
            self.assertLessEqual(chunk.estimated_tokens, 140)
            if idx > 0:
                self.assertIn("Article 4 Service Level Obligations", chunk.text)

    def test_token_budget_gate_prioritizes_risk_clauses_when_degraded(self) -> None:
        # Build a long contract: 10 low-priority boilerplate clauses + 2 high-risk clauses.
        boilerplate = [
            f"Article {i} General Notices\n"
            + ("Standard administrative mailing notice text without commercial impact. " * 12)
            for i in range(1, 11)
        ]
        risk_clauses = [
            "Article 11 Payment Terms\nBuyer shall pay USD 800,000 within 120 days.",
            "Article 12 Liability Cap\nVendor accepts unlimited liability for all indirect damages.",
        ]
        full_text = "\n".join([*boilerplate, *risk_clauses])
        chunker = ClauseChunker(max_chunk_tokens=300)
        chunks = chunker.chunk_document(doc_role="main_contract", text=full_text)
        self.assertGreater(estimate_tokens(full_text), 500)

        gate = TokenBudgetGate(max_batch_tokens=200, max_total_tokens=450)
        plan = gate.plan(doc_role="main_contract", chunks=chunks)

        self.assertTrue(plan.budget_degraded)
        self.assertLessEqual(plan.selected_tokens, 450)
        self.assertGreater(len(plan.deferred_chunks), 0)

        selected_headings = [
            c.heading for b in plan.selected_batches for c in b.chunks
        ]
        self.assertTrue(any("Article 11" in h for h in selected_headings))
        self.assertTrue(any("Article 12" in h for h in selected_headings))


if __name__ == "__main__":
    unittest.main()
