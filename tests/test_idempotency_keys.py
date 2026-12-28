"""Tests for ACID external idempotency keys (replay, conflict detection, rollback)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contract_agent.domain import (
    CaseState,
    IdempotencyConflictError,
    InvalidTransitionError,
    SubTaskSpec,
    SubTaskStatus,
)
from contract_agent.state_machine import StateMachineEngine


class TestIdempotencyKeys(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.engine = StateMachineEngine(Path(self._tmpdir.name) / "idem.db")

    def tearDown(self) -> None:
        self.engine.close()
        self._tmpdir.cleanup()

    def test_create_case_replay_and_conflict(self) -> None:
        first = self.engine.create_case(
            title="Vendor NDA",
            actor_id="alice",
            idempotency_key="idem-create-001",
        )
        self.assertFalse(first.idempotent_replay)

        # Identical retry replays exact same case_id without creating a duplicate.
        second = self.engine.create_case(
            title="Vendor NDA",
            actor_id="alice",
            idempotency_key="idem-create-001",
        )
        self.assertTrue(second.idempotent_replay)
        self.assertEqual(second.case.case_id, first.case.case_id)
        self.assertEqual(len(self.engine.list_audit_events(first.case.case_id)), 1)

        # Same key with different payload -> IdempotencyConflictError.
        with self.assertRaises(IdempotencyConflictError):
            self.engine.create_case(
                title="Vendor NDA (Different Title)",
                actor_id="alice",
                idempotency_key="idem-create-001",
            )

        # Same key reused on a different operation -> IdempotencyConflictError.
        with self.assertRaises(IdempotencyConflictError):
            self.engine.start_ingesting(
                case_id=first.case.case_id,
                actor_id="alice",
                idempotency_key="idem-create-001",
            )

    def test_retry_succeeds_even_after_subsequent_state_and_epoch_advance(self) -> None:
        case = self.engine.create_case(title="E-Sign Retry", actor_id="alice").case
        reg1 = self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="nda.txt",
            content=b"Synthetic NDA text.",
            actor_id="alice",
            idempotency_key="idem-doc-1",
        )
        self.assertFalse(reg1.idempotent_replay)

        self.engine.start_ingesting(case_id=case.case_id, actor_id="orch")
        batch = self.engine.start_verifying(
            case_id=case.case_id,
            task_specs=[SubTaskSpec(task_type="diff")],
            actor_id="orch",
        )
        sub_res = self.engine.submit_subtask_result(
            case_id=case.case_id,
            subtask_id=batch.subtasks[0].subtask_id,
            expected_epoch=batch.case.epoch,
            status=SubTaskStatus.COMPLETED,
            result={"ok": True},
            actor_id="worker",
            idempotency_key="idem-subtask-1",
        )
        self.assertFalse(sub_res.idempotent_replay)
        reviewed = self.engine.complete_verification(
            case_id=case.case_id, actor_id="orch"
        ).case

        # Approve with idempotency key, then advance all the way to SIGNING.
        approve_1 = self.engine.approve_case(
            case_id=case.case_id,
            actor_id="legal_bob",
            comment="Approved",
            expected_epoch=reviewed.epoch,
            idempotency_key="idem-approve-1",
        )
        self.assertFalse(approve_1.idempotent_replay)

        sign_1 = self.engine.start_signing(
            case_id=case.case_id,
            actor_id="esign",
            idempotency_key="idem-sign-1",
        )
        self.assertFalse(sign_1.idempotent_replay)
        self.assertEqual(sign_1.case.state, CaseState.SIGNING)

        # Delayed network retries of earlier operations MUST replay cleanly!
        approve_retry = self.engine.approve_case(
            case_id=case.case_id,
            actor_id="legal_bob",
            comment="Approved",
            expected_epoch=reviewed.epoch,
            idempotency_key="idem-approve-1",
        )
        self.assertTrue(approve_retry.idempotent_replay)
        self.assertEqual(approve_retry.case.state, CaseState.APPROVED)

        sign_retry = self.engine.start_signing(
            case_id=case.case_id,
            actor_id="esign",
            idempotency_key="idem-sign-1",
        )
        self.assertTrue(sign_retry.idempotent_replay)
        self.assertEqual(
            sign_retry.case.signing_external_ref, sign_1.case.signing_external_ref
        )

        # Current persisted state remains SIGNING (replays did not regress state).
        self.assertEqual(self.engine.get_case(case.case_id).state, CaseState.SIGNING)

    def test_failed_operation_rolls_back_and_does_not_poison_idempotency_key(self) -> None:
        case = self.engine.create_case(title="Rollback Test", actor_id="alice").case

        # Attempt approve_case while still in DRAFT -> fails and rolls back.
        with self.assertRaises(InvalidTransitionError):
            self.engine.approve_case(
                case_id=case.case_id,
                actor_id="legal_bob",
                idempotency_key="idem-approve-retryable",
            )

        # Advance legitimately to REVIEW_PENDING.
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="v1.txt",
            content=b"Valid contract.",
            actor_id="alice",
        )
        self.engine.start_ingesting(case_id=case.case_id, actor_id="orch")
        batch = self.engine.start_verifying(
            case_id=case.case_id,
            task_specs=[SubTaskSpec(task_type="diff")],
            actor_id="orch",
        )
        self.engine.submit_subtask_result(
            case_id=case.case_id,
            subtask_id=batch.subtasks[0].subtask_id,
            expected_epoch=batch.case.epoch,
            status=SubTaskStatus.COMPLETED,
            result={"ok": True},
            actor_id="worker",
        )
        self.engine.complete_verification(case_id=case.case_id, actor_id="orch")

        # Reusing the same idempotency_key now succeeds cleanly!
        approved = self.engine.approve_case(
            case_id=case.case_id,
            actor_id="legal_bob",
            idempotency_key="idem-approve-retryable",
        )
        self.assertFalse(approved.idempotent_replay)
        self.assertEqual(approved.case.state, CaseState.APPROVED)


if __name__ == "__main__":
    unittest.main()
