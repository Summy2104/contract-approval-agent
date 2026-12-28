"""Tests for SHA-256 document fingerprinting and cascade invalidation."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from contract_agent.domain import (
    AuditEventType,
    CaseState,
    DocumentMutationNotAllowedError,
    InvalidTransitionError,
    SubTaskSpec,
    SubTaskStatus,
)
from contract_agent.state_machine import StateMachineEngine


class TestDocumentCascadeInvalidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.engine = StateMachineEngine(Path(self._tmpdir.name) / "docs.db")

    def tearDown(self) -> None:
        self.engine.close()
        self._tmpdir.cleanup()

    def _build_reviewed_case(self) -> tuple[str, str]:
        case = self.engine.create_case(title="SaaS Supply Agreement", actor_id="alice").case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="main_v1.txt",
            content=b"Main contract v1: total fee USD 100,000.",
            actor_id="alice",
        )
        self.engine.start_ingesting(case_id=case.case_id, actor_id="orch")
        batch = self.engine.start_verifying(
            case_id=case.case_id,
            task_specs=[
                SubTaskSpec(task_type="diff_compare"),
                SubTaskSpec(task_type="clause_review"),
            ],
            actor_id="orch",
        )
        for st in batch.subtasks:
            self.engine.submit_subtask_result(
                case_id=case.case_id,
                subtask_id=st.subtask_id,
                expected_epoch=batch.case.epoch,
                status=SubTaskStatus.COMPLETED,
                result={"verified": True},
                actor_id="worker",
            )
        reviewed = self.engine.complete_verification(
            case_id=case.case_id, actor_id="orch"
        ).case
        assert reviewed.doc_bundle_hash is not None
        return case.case_id, reviewed.doc_bundle_hash

    def test_same_content_reupload_is_noop_and_preserves_evidence(self) -> None:
        case_id, bundle_hash = self._build_reviewed_case()
        before = self.engine.get_case(case_id)

        reg = self.engine.register_document(
            case_id=case_id,
            doc_role="main_contract",
            filename="main_v1_renamed.txt",
            content=b"Main contract v1: total fee USD 100,000.",
            actor_id="alice",
        )
        self.assertFalse(reg.changed)
        self.assertEqual(reg.invalidated_subtask_ids, ())
        self.assertEqual(reg.case.state, CaseState.REVIEW_PENDING)
        self.assertEqual(reg.case.epoch, before.epoch)
        self.assertEqual(reg.case.doc_revision, before.doc_revision)
        self.assertEqual(reg.case.doc_bundle_hash, bundle_hash)

        # Evidence remains valid and approval still works.
        valid_subtasks = self.engine.list_subtasks(case_id, valid_only=True)
        self.assertEqual(len(valid_subtasks), 2)
        approved = self.engine.approve_case(case_id=case_id, actor_id="legal_bob").case
        self.assertEqual(approved.state, CaseState.APPROVED)

    def test_content_change_in_review_pending_invalidates_evidence_and_rolls_back(
        self,
    ) -> None:
        case_id, old_bundle = self._build_reviewed_case()
        before = self.engine.get_case(case_id)

        reg = self.engine.register_document(
            case_id=case_id,
            doc_role="main_contract",
            filename="main_v2.txt",
            content=b"Main contract v2: total fee USD 150,000.",
            actor_id="alice",
        )
        self.assertTrue(reg.changed)
        self.assertEqual(reg.previous_state, CaseState.REVIEW_PENDING)
        self.assertEqual(reg.case.state, CaseState.INGESTING)
        self.assertEqual(reg.case.epoch, before.epoch + 1)
        self.assertEqual(reg.case.doc_revision, before.doc_revision + 1)
        self.assertNotEqual(reg.case.doc_bundle_hash, old_bundle)
        self.assertEqual(len(reg.invalidated_subtask_ids), 2)

        # All prior subtasks are INVALIDATED (history preserved, is_valid=False).
        all_subtasks = self.engine.list_subtasks(case_id)
        self.assertEqual(len(all_subtasks), 2)
        for st in all_subtasks:
            self.assertEqual(st.status, SubTaskStatus.INVALIDATED)
            self.assertFalse(st.is_valid)
            self.assertIsNotNone(st.result)  # Historical result kept for audit
            self.assertIn("document_changed:main_contract", st.invalidation_reason or "")

        # Document version history preserved with only v2 active.
        all_docs = self.engine.list_documents(case_id, active_only=False)
        self.assertEqual(len(all_docs), 2)
        self.assertFalse(all_docs[0].is_active)
        self.assertEqual(all_docs[0].version, 1)
        self.assertTrue(all_docs[1].is_active)
        self.assertEqual(all_docs[1].version, 2)

        # Cannot approve with invalidated evidence.
        with self.assertRaises(InvalidTransitionError):
            self.engine.approve_case(case_id=case_id, actor_id="legal_bob")

    def test_content_change_in_approved_revokes_approval(self) -> None:
        case_id, _ = self._build_reviewed_case()
        approved = self.engine.approve_case(
            case_id=case_id, actor_id="legal_bob", comment="LGTM"
        ).case
        self.assertEqual(approved.state, CaseState.APPROVED)
        self.assertEqual(approved.approved_by, "legal_bob")

        # Sneaky document edit before signing revokes approval and forces re-ingestion!
        reg = self.engine.register_document(
            case_id=case_id,
            doc_role="main_contract",
            filename="main_v2_sneaky.txt",
            content=b"Main contract v2: payment within 180 days.",
            actor_id="vendor_rep",
        )
        self.assertTrue(reg.changed)
        self.assertEqual(reg.case.state, CaseState.INGESTING)
        self.assertIsNone(reg.case.approved_by)
        self.assertIsNone(reg.case.approved_at)
        self.assertIsNone(reg.case.approval_comment)

        # Cannot start signing after approval was revoked.
        with self.assertRaises(InvalidTransitionError):
            self.engine.start_signing(case_id=case_id, actor_id="esign")

    def test_content_change_while_paused_forces_resume_to_ingesting(self) -> None:
        case_id, _ = self._build_reviewed_case()
        paused = self.engine.pause_case(case_id=case_id, actor_id="alice").case
        self.assertEqual(paused.state, CaseState.PAUSED)
        self.assertEqual(paused.paused_from_state, CaseState.REVIEW_PENDING)

        # Modify contract while paused.
        reg = self.engine.register_document(
            case_id=case_id,
            doc_role="main_contract",
            filename="main_v2.txt",
            content=b"Updated while paused.",
            actor_id="alice",
        )
        self.assertEqual(reg.case.state, CaseState.PAUSED)
        self.assertTrue(reg.case.needs_reingest)
        self.assertEqual(len(reg.invalidated_subtask_ids), 2)

        # Resume MUST drop back to INGESTING rather than stale REVIEW_PENDING!
        resumed = self.engine.resume_case(case_id=case_id, actor_id="alice").case
        self.assertEqual(resumed.state, CaseState.INGESTING)
        self.assertFalse(resumed.needs_reingest)

    def test_multi_document_supplement_add_and_remove_cascade(self) -> None:
        case_id, bundle_v1 = self._build_reviewed_case()

        # Adding a supplement alters bundle hash and invalidates prior review.
        added = self.engine.register_document(
            case_id=case_id,
            doc_role="supplement_1",
            filename="supplement_1.txt",
            content=b"Supplement 1: overrides section 4 penalty clause.",
            actor_id="alice",
        )
        self.assertTrue(added.changed)
        self.assertEqual(added.case.state, CaseState.INGESTING)
        self.assertNotEqual(added.case.doc_bundle_hash, bundle_v1)
        self.assertEqual(len(self.engine.list_documents(case_id, active_only=True)), 2)

        # Removing supplement_1 restores exact original bundle hash (content-addressed)!
        removed = self.engine.remove_document(
            case_id=case_id, doc_role="supplement_1", actor_id="alice"
        )
        self.assertTrue(removed.changed)
        self.assertFalse(removed.document.is_active)
        self.assertEqual(removed.case.doc_bundle_hash, bundle_v1)
        events = [e.event_type for e in self.engine.list_audit_events(case_id)]
        self.assertIn(AuditEventType.DOCUMENT_REMOVED, events)

    def test_document_mutations_blocked_in_locked_states(self) -> None:
        case_id, _ = self._build_reviewed_case()
        self.engine.approve_case(case_id=case_id, actor_id="legal_bob")
        self.engine.start_signing(case_id=case_id, actor_id="esign")

        # SIGNING locks documents.
        with self.assertRaises(DocumentMutationNotAllowedError):
            self.engine.register_document(
                case_id=case_id,
                doc_role="main_contract",
                filename="tamper.txt",
                content=b"tampered after signing started",
                actor_id="attacker",
            )
        with self.assertRaises(DocumentMutationNotAllowedError):
            self.engine.remove_document(
                case_id=case_id, doc_role="main_contract", actor_id="attacker"
            )

        # ARCHIVED locks documents.
        self.engine.archive_case(case_id=case_id, actor_id="archive")
        with self.assertRaises(DocumentMutationNotAllowedError):
            self.engine.register_document(
                case_id=case_id,
                doc_role="main_contract",
                filename="tamper2.txt",
                content=b"tampered after archive",
                actor_id="attacker",
            )

    def test_precomputed_sha256_validation(self) -> None:
        case = self.engine.create_case(title="Hash Validation", actor_id="alice").case
        valid_hash = hashlib.sha256(b"hello").hexdigest()
        res = self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="hello.txt",
            sha256=valid_hash,
            byte_size=5,
            actor_id="alice",
        )
        self.assertEqual(res.document.sha256, valid_hash)

        with self.assertRaises(ValueError):
            self.engine.register_document(
                case_id=case.case_id,
                doc_role="main_contract",
                filename="bad.txt",
                sha256="not-a-valid-sha256",
                byte_size=5,
                actor_id="alice",
            )
        with self.assertRaises(ValueError):
            self.engine.register_document(
                case_id=case.case_id,
                doc_role="main_contract",
                filename="mismatch.txt",
                content=b"actual bytes",
                sha256=valid_hash,
                actor_id="alice",
            )


if __name__ == "__main__":
    unittest.main()
