"""Tests for pluggable OCR fallback interface and degraded scanned-document warnings."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contract_agent.chunking import (
    DocumentTextExtractor,
    MockOCRProvider,
    OCRResult,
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
from contract_agent.state_machine import StateMachineEngine


class TestOCRFallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.doc_store = self.root / "staged"
        self.diff_out = self.root / "diff_out"
        self.doc_store.mkdir(parents=True, exist_ok=True)
        self.sm = StateMachineEngine(self.root / "ocr.db")
        self.diff = DraftableDiffAdapter(
            allowed_root=self.doc_store,
            output_root=self.diff_out,
            mode="local",
        )

    def tearDown(self) -> None:
        self.sm.close()
        self._tmpdir.cleanup()

    def _make_orchestrator(self, ocr_provider: MockOCRProvider | None) -> CodeFirstOrchestrator:
        return CodeFirstOrchestrator(
            state_machine=self.sm,
            diff_engine=self.diff,
            llm_provider=DeterministicMockLLMProvider(),
            contract_system=MockContractSystemAdapter(),
            esign_port=MockESignAdapter(),
            archive_port=MockArchiveAdapter(),
            document_store_dir=self.doc_store,
            ocr_provider=ocr_provider,
        )

    def test_text_document_bypasses_ocr(self) -> None:
        mock_ocr = MockOCRProvider()
        extractor = DocumentTextExtractor(ocr_provider=mock_ocr)
        report = extractor.extract(
            filename="clean.txt",
            raw_bytes=b"Article 1 Payment within 30 days.",
        )
        self.assertEqual(report.status, "TEXT_EXTRACTED")
        self.assertFalse(report.used_ocr)
        self.assertEqual(mock_ocr.call_count, 0)

    def test_scanned_pdf_without_ocr_provider_escalates_high_risk_warning(self) -> None:
        orch = self._make_orchestrator(ocr_provider=None)
        case = self.sm.create_case(title="Unreadable Scan", actor_id="alice").case
        fake_pdf = b"%PDF-1.4\n%binary-scanned-image-only-stream\x00\x01\x02"

        run = orch.run_verification(
            case_id=case.case_id,
            actor_id="orch",
            documents=[DocumentInput("main_contract", "scanned_msa.pdf", fake_pdf)],
        )
        self.assertEqual(run.case.state, CaseState.REVIEW_PENDING)
        self.assertEqual(
            run.ocr_reports["main_contract"]["status"], "OCR_REQUIRED_UNRESOLVED"
        )
        self.assertIn(
            "RULE_OCR_UNRESOLVED:main_contract",
            {r.rule_id for r in run.rule_findings},
        )
        # Never treated as low risk!
        self.assertEqual(run.semantic_review.risk_level, "high")

    def test_scanned_pdf_with_high_confidence_ocr_extracts_and_checks_clauses(self) -> None:
        mock_ocr = MockOCRProvider()
        fake_pdf = b"%PDF-1.4\n%scanned-image-bytes-high-quality"
        mock_ocr.register_result(
            raw_bytes=fake_pdf,
            result=OCRResult(
                text=(
                    "Article 1 Payment Terms\n"
                    "Buyer shall pay USD 120,000 within 120 days.\n"
                ),
                confidence=0.96,
                page_count=2,
                provider_name="mock-paddle-ocr",
            ),
        )
        orch = self._make_orchestrator(ocr_provider=mock_ocr)
        case = self.sm.create_case(title="OCR High Confidence", actor_id="alice").case

        run = orch.run_verification(
            case_id=case.case_id,
            actor_id="orch",
            documents=[DocumentInput("main_contract", "scanned_good.pdf", fake_pdf)],
        )
        self.assertEqual(mock_ocr.call_count, 1)
        self.assertEqual(run.ocr_reports["main_contract"]["status"], "OCR_FALLBACK_OK")
        self.assertTrue(run.ocr_reports["main_contract"]["used_ocr"])
        self.assertEqual(run.ocr_reports["main_contract"]["ocr_confidence"], 0.96)
        # Extracted 120-day payment term was caught by deterministic rules!
        self.assertIn(
            "RULE_EXTREME_PAYMENT_TERM", {r.rule_id for r in run.rule_findings}
        )

    def test_scanned_pdf_with_low_confidence_ocr_propagates_warning(self) -> None:
        mock_ocr = MockOCRProvider()
        blurry_pdf = b"%PDF-1.4\n%blurry-fax-scan"
        mock_ocr.register_result(
            raw_bytes=blurry_pdf,
            result=OCRResult(
                text="Article 1 Standard Agreement. Payment within 30 days.",
                confidence=0.58,
                page_count=3,
                low_confidence_pages=(2, 3),
                provider_name="mock-paddle-ocr",
            ),
        )
        orch = self._make_orchestrator(ocr_provider=mock_ocr)
        case = self.sm.create_case(title="OCR Blurry Scan", actor_id="alice").case

        run = orch.run_verification(
            case_id=case.case_id,
            actor_id="orch",
            documents=[DocumentInput("main_contract", "blurry.pdf", blurry_pdf)],
        )
        self.assertEqual(
            run.ocr_reports["main_contract"]["status"], "OCR_LOW_CONFIDENCE"
        )
        self.assertEqual(
            run.ocr_reports["main_contract"]["low_confidence_pages"], [2, 3]
        )
        self.assertIn(
            "RULE_OCR_LOW_CONFIDENCE:main_contract",
            {r.rule_id for r in run.rule_findings},
        )
        self.assertEqual(run.semantic_review.risk_level, "medium")


if __name__ == "__main__":
    unittest.main()
