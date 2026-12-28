"""Tests for SQLite task-level Checkpoints, multi-doc isolation, and main-vs-supplement cross-checking."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from contract_agent.chunking import (
    CrossDocumentChecker,
    IsolatedDocumentContext,
    TaskCheckpointStore,
    TokenBudgetGate,
)
from contract_agent.diff import DraftableDiffAdapter
from contract_agent.domain import CaseState
from contract_agent.orchestrator import CodeFirstOrchestrator, DocumentInput
from contract_agent.ports import (
    DeterministicMockLLMProvider,
    MockArchiveAdapter,
    MockContractSystemAdapter,
    MockESignAdapter,
)
from contract_agent.state_machine import SQLiteDatabase, StateMachineEngine


class TestCheckpointsAndCrossDoc(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.db_path = self.root / "v03.db"
        self.doc_store = self.root / "staged"
        self.diff_out = self.root / "diff_out"
        self.doc_store.mkdir(parents=True, exist_ok=True)

        self.sm = StateMachineEngine(self.db_path)
        self.diff = DraftableDiffAdapter(
            allowed_root=self.doc_store,
            output_root=self.diff_out,
            mode="local",
        )
        self.orch = CodeFirstOrchestrator(
            state_machine=self.sm,
            diff_engine=self.diff,
            llm_provider=DeterministicMockLLMProvider(),
            contract_system=MockContractSystemAdapter(),
            esign_port=MockESignAdapter(),
            archive_port=MockArchiveAdapter(),
            document_store_dir=self.doc_store,
        )

    def tearDown(self) -> None:
        self.sm.close()
        self._tmpdir.cleanup()

    def test_checkpoint_store_isolation_persistence_and_sha256_invalidation(self) -> None:
        store = TaskCheckpointStore(self.sm.db)
        sha_main = hashlib.sha256(b"main v1").hexdigest()
        sha_supp_v1 = hashlib.sha256(b"supp v1").hexdigest()
        sha_supp_v2 = hashlib.sha256(b"supp v2").hexdigest()

        store.save_checkpoint(
            case_id="case_1",
            doc_role="main_contract",
            doc_sha256=sha_main,
            chunk_id="clause_001",
            stage="chunk_rule_scan",
            epoch=2,
            output={"findings": []},
        )
        store.save_checkpoint(
            case_id="case_1",
            doc_role="supplement_1",
            doc_sha256=sha_supp_v1,
            chunk_id="clause_001",
            stage="chunk_rule_scan",
            epoch=2,
            output={"findings": [{"rule_id": "OLD"}]},
        )

        # Multi-contract isolation: same chunk_id under different doc_roles stays separate.
        main_loaded = store.load_checkpoints(
            case_id="case_1",
            doc_role="main_contract",
            doc_sha256=sha_main,
            stage="chunk_rule_scan",
        )
        self.assertEqual(main_loaded["clause_001"].output["findings"], [])

        # New SHA-256 for supplement_1 automatically yields empty checkpoints (no stale reuse!).
        supp_v2_loaded = store.load_checkpoints(
            case_id="case_1",
            doc_role="supplement_1",
            doc_sha256=sha_supp_v2,
            stage="chunk_rule_scan",
        )
        self.assertEqual(supp_v2_loaded, {})

        # Purging stale supplement checkpoints does NOT touch main_contract.
        purged = store.purge_stale_for_role(
            case_id="case_1", doc_role="supplement_1", keep_sha256=sha_supp_v2
        )
        self.assertEqual(purged, 1)

        # Reopen fresh DB instance to prove WAL durability.
        fresh_db = SQLiteDatabase(self.db_path)
        try:
            fresh_store = TaskCheckpointStore(fresh_db)
            persisted = fresh_store.load_checkpoints(
                case_id="case_1",
                doc_role="main_contract",
                doc_sha256=sha_main,
                stage="chunk_rule_scan",
            )
            self.assertIn("clause_001", persisted)
        finally:
            fresh_db.close()

    def test_cross_document_checker_english_and_chinese_conflicts(self) -> None:
        checker = CrossDocumentChecker()

        # 1) English main vs hostile supplement
        main_en = IsolatedDocumentContext(
            case_id="c1",
            doc_role="main_contract",
            filename="msa.txt",
            doc_sha256="a" * 64,
            extracted_text=(
                "Party A: Alpha Corp\nParty B: Beta Cloud Inc\n"
                "Total Fee: USD 100,000. Payment within 30 days.\n"
                "Liability is capped at 100% of fees paid.\n"
                "Expiry date: 2027-12-31.\n"
                "Disputes resolved by Beijing Arbitration.\n"
            ),
            used_ocr=False,
            ocr_confidence=None,
        )
        supp_en = IsolatedDocumentContext(
            case_id="c1",
            doc_role="supplement_1",
            filename="supp1.txt",
            doc_sha256="b" * 64,
            extracted_text=(
                "Party A: Alpha Corp\nParty B: Gamma Shell LLC\n"
                "Total Fee: USD 180,000. Payment within 120 days.\n"
                "Vendor accepts unlimited liability.\n"
                "Expiry date: 2028-06-30.\n"
                "Disputes governed by New York law.\n"
            ),
            used_ocr=False,
            ocr_confidence=None,
        )
        audit_en = checker.compare_main_and_supplements(
            main_context=main_en, supplement_contexts=(supp_en,)
        )
        self.assertEqual(audit_en.risk_level, "high")
        conflict_ids = {c.conflict_id for c in audit_en.conflicts}
        self.assertIn("CROSS_DOC_PARTY_MISMATCH", conflict_ids)
        self.assertIn("CROSS_DOC_AMOUNT_CONFLICT", conflict_ids)
        self.assertIn("CROSS_DOC_PAYMENT_CONFLICT", conflict_ids)
        self.assertIn("CROSS_DOC_LIABILITY_CAP_BREACH", conflict_ids)
        self.assertIn("CROSS_DOC_JURISDICTION_CONFLICT", conflict_ids)
        self.assertIn("CROSS_DOC_EXPIRY_CONFLICT", conflict_ids)
        self.assertIn("CROSS_DOC_IMPLICIT_OVERRIDE", conflict_ids)

        # 2) Chinese main vs Chinese supplement
        main_zh = IsolatedDocumentContext(
            case_id="c2",
            doc_role="main_contract",
            filename="main_zh.txt",
            doc_sha256="c" * 64,
            extracted_text=(
                "甲方：星辰科技有限公司\n乙方：云帆数据有限公司\n"
                "第一条 合同总金额为人民币100万元，付款周期为30日。\n"
                "第二条 双方责任上限为合同总额的100%。\n"
                "第三条 争议提交北京仲裁委员会解决。\n"
            ),
            used_ocr=False,
            ocr_confidence=None,
        )
        supp_zh = IsolatedDocumentContext(
            case_id="c2",
            doc_role="supplement_1",
            filename="supp_zh.txt",
            doc_sha256="d" * 64,
            extracted_text=(
                "甲方：星辰科技有限公司\n乙方：云帆数据有限公司\n"
                "第一条 变更主合同第一条：合同总金额调整为人民币150万元，付款周期为90日。\n"
                "第二条 乙方取消违约金上限并承担全部无限责任。\n"
                "第三条 争议提交上海仲裁委员会解决。\n"
            ),
            used_ocr=False,
            ocr_confidence=None,
        )
        audit_zh = checker.compare_main_and_supplements(
            main_context=main_zh, supplement_contexts=(supp_zh,)
        )
        self.assertEqual(audit_zh.risk_level, "high")
        zh_ids = {c.conflict_id for c in audit_zh.conflicts}
        self.assertIn("CROSS_DOC_AMOUNT_CONFLICT", zh_ids)
        self.assertIn("CROSS_DOC_PAYMENT_CONFLICT", zh_ids)
        self.assertIn("CROSS_DOC_LIABILITY_CAP_BREACH", zh_ids)
        self.assertIn("CROSS_DOC_JURISDICTION_CONFLICT", zh_ids)
        # Explicit amendment reference was present, so no implicit override warning.
        self.assertNotIn("CROSS_DOC_IMPLICIT_OVERRIDE", zh_ids)

    def test_orchestrator_end_to_end_cross_doc_and_checkpoint_reuse_on_supplement_revision(
        self,
    ) -> None:
        case = self.sm.create_case(title="Main + Supplement Deal", actor_id="alice").case
        main_bytes = (
            "Article 1 Commercial Terms\n"
            "Party A: Alpha Corp\nParty B: Beta Corp\n"
            "Total Fee: USD 100,000. Payment within 30 days.\n"
            "Article 2 Liability\n"
            "Liability is capped at 100% of fees.\n"
        ).encode("utf-8")
        supp_v1 = (
            "Article 1 Supplement Pricing\n"
            "Total Fee: USD 180,000. Vendor accepts unlimited liability.\n"
        ).encode("utf-8")

        run1 = self.orch.run_verification(
            case_id=case.case_id,
            actor_id="orch",
            documents=[
                DocumentInput("main_contract", "main.txt", main_bytes),
                DocumentInput("supplement_1", "supp_v1.txt", supp_v1),
            ],
        )
        self.assertEqual(run1.case.state, CaseState.REVIEW_PENDING)
        self.assertIsNotNone(run1.cross_doc_result)
        assert run1.cross_doc_result is not None
        self.assertEqual(run1.cross_doc_result["risk_level"], "high")
        self.assertEqual(run1.semantic_review.risk_level, "high")
        self.assertEqual(run1.checkpoints_reused, 0)
        self.assertIn("main_contract", run1.chunk_plans)
        self.assertIn("supplement_1", run1.chunk_plans)

        # Revise ONLY supplement_1 to align with main contract.
        # State machine cascades case back to INGESTING, but main_contract's SHA-256
        # did not change so its chunk checkpoints are reused cleanly!
        supp_v2 = (
            "Article 1 Supplement Alignment\n"
            "Total Fee: USD 100,000. Payment within 30 days.\n"
        ).encode("utf-8")
        run2 = self.orch.run_verification(
            case_id=case.case_id,
            actor_id="orch",
            documents=[DocumentInput("supplement_1", "supp_v2.txt", supp_v2)],
        )
        self.assertEqual(run2.case.state, CaseState.REVIEW_PENDING)
        assert run2.cross_doc_result is not None
        self.assertEqual(run2.cross_doc_result["conflict_count"], 0)
        self.assertEqual(run2.cross_doc_result["risk_level"], "low")
        self.assertGreaterEqual(run2.checkpoints_reused, 2)  # main_contract's 2 clauses reused

    def test_orchestrator_emits_token_budget_degraded_finding_on_long_contract(self) -> None:
        tight_orch = CodeFirstOrchestrator(
            state_machine=self.sm,
            diff_engine=self.diff,
            llm_provider=DeterministicMockLLMProvider(),
            contract_system=MockContractSystemAdapter(),
            esign_port=MockESignAdapter(),
            archive_port=MockArchiveAdapter(),
            document_store_dir=self.doc_store,
            token_budget_gate=TokenBudgetGate(
                max_batch_tokens=100, max_total_tokens=200
            ),
        )
        case = self.sm.create_case(title="Long Contract Budget", actor_id="alice").case
        long_text = "\n".join(
            [
                f"Article {i} Clause\n" + ("Standard clause content for testing token budget. " * 8)
                for i in range(1, 10)
            ]
        ).encode("utf-8")
        run = tight_orch.run_verification(
            case_id=case.case_id,
            actor_id="orch",
            documents=[DocumentInput("main_contract", "long.txt", long_text)],
        )
        self.assertTrue(run.chunk_plans["main_contract"]["budget_degraded"])
        self.assertIn(
            "RULE_TOKEN_BUDGET_DEGRADED:main_contract",
            {r.rule_id for r in run.rule_findings},
        )


if __name__ == "__main__":
    unittest.main()
