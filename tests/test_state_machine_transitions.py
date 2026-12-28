"""Tests for forward transitions, reverse states (PAUSED/CANCELLING/CANCELED), and guards."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contract_agent.domain import (
    AuditEventType,
    CaseState,
    InvalidTransitionError,
    PreconditionFailedError,
    SubTaskSpec,
    SubTaskStatus,
)
from contract_agent.state_machine import StateMachineEngine


class TestStateMachineTransitions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "state.db"
        self.engine = StateMachineEngine(self.db_path)

    def tearDown(self) -> None:
        self.engine.close()
        self._tmpdir.cleanup()

    def _advance_to_verifying(
        self, task_types: tuple[str, ...] = ("diff_compare", "clause_review")
    ) -> tuple[str, int, tuple[str, ...]]:
        case = self.engine.create_case(
            title="Synthetic MSA 2026", actor_id="user_alice"
        ).case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="msa_v1.txt",
            content=b"Synthetic MSA v1: payment within 30 days.",
            actor_id="user_alice",
        )
        self.engine.start_ingesting(case_id=case.case_id, actor_id="orchestrator")
        batch = self.engine.start_verifying(
            case_id=case.case_id,
            task_specs=[SubTaskSpec(task_type=t) for t in task_types],
            actor_id="orchestrator",
        )
        return (
            case.case_id,
            batch.case.epoch,
            tuple(s.subtask_id for s in batch.subtasks),
        )

    def test_sqlite_wal_pragmas_enabled(self) -> None:
        pragmas = self.engine.db.get_pragmas()
        self.assertEqual(pragmas["journal_mode"].lower(), "wal")
        self.assertEqual(pragmas["foreign_keys"], 1)
        self.assertEqual(pragmas["synchronous"], 2)  # FULL
        self.assertEqual(pragmas["busy_timeout"], 5000)

    def test_full_forward_lifecycle_happy_path(self) -> None:
        case_id, epoch, subtask_ids = self._advance_to_verifying()

        for sid in subtask_ids:
            self.engine.start_subtask(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=epoch,
                actor_id="worker_1",
            )
            self.engine.submit_subtask_result(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=epoch,
                status=SubTaskStatus.COMPLETED,
                result={"risk_level": "low", "findings": []},
                actor_id="worker_1",
            )

        res = self.engine.complete_verification(
            case_id=case_id, actor_id="orchestrator", expected_epoch=epoch
        )
        self.assertEqual(res.case.state, CaseState.REVIEW_PENDING)
        self.assertEqual(res.case.epoch, epoch + 1)

        res = self.engine.approve_case(
            case_id=case_id,
            actor_id="legal_bob",
            comment="All clauses verified.",
            expected_epoch=res.case.epoch,
        )
        self.assertEqual(res.case.state, CaseState.APPROVED)
        self.assertEqual(res.case.approved_by, "legal_bob")
        self.assertEqual(res.case.approval_comment, "All clauses verified.")

        res = self.engine.start_signing(
            case_id=case_id,
            actor_id="esign_gateway",
            external_ref="env-2026-0001",
            idempotency_key="sign-case-1",
        )
        self.assertEqual(res.case.state, CaseState.SIGNING)
        self.assertEqual(res.case.signing_external_ref, "env-2026-0001")

        res = self.engine.archive_case(
            case_id=case_id,
            actor_id="archive_gateway",
            archive_ref="arc-2026-0001",
        )
        self.assertEqual(res.case.state, CaseState.ARCHIVED)
        self.assertEqual(res.case.archive_ref, "arc-2026-0001")

        # Terminal state ARCHIVED rejects any further transitions.
        with self.assertRaises(InvalidTransitionError):
            self.engine.request_cancel(case_id=case_id, actor_id="user_alice")
        with self.assertRaises(InvalidTransitionError):
            self.engine.pause_case(case_id=case_id, actor_id="user_alice")

    def test_rejection_and_revision_loop(self) -> None:
        case_id, epoch, subtask_ids = self._advance_to_verifying(("diff_compare",))
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=subtask_ids[0],
            expected_epoch=epoch,
            status=SubTaskStatus.COMPLETED,
            result={"risk_level": "high"},
            actor_id="worker_diff",
        )
        self.engine.complete_verification(case_id=case_id, actor_id="orchestrator")

        rejected = self.engine.reject_case(
            case_id=case_id,
            actor_id="legal_bob",
            reason="Liability cap unacceptable.",
        ).case
        self.assertEqual(rejected.state, CaseState.REJECTED)
        self.assertEqual(rejected.rejection_reason, "Liability cap unacceptable.")

        # Uploading revised contract transitions REJECTED -> INGESTING and bumps epoch.
        reg = self.engine.register_document(
            case_id=case_id,
            doc_role="main_contract",
            filename="msa_v2.txt",
            content=b"Synthetic MSA v2: liability capped at 100% contract value.",
            actor_id="user_alice",
        )
        self.assertTrue(reg.changed)
        self.assertEqual(reg.case.state, CaseState.INGESTING)
        self.assertEqual(reg.case.epoch, rejected.epoch + 1)
        self.assertIsNone(reg.case.rejection_reason)

        # Re-verify and approve cleanly.
        batch = self.engine.start_verifying(
            case_id=case_id,
            task_specs=[SubTaskSpec(task_type="diff_compare")],
            actor_id="orchestrator",
        )
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=batch.subtasks[0].subtask_id,
            expected_epoch=batch.case.epoch,
            status=SubTaskStatus.COMPLETED,
            result={"risk_level": "low"},
            actor_id="worker_diff",
        )
        self.engine.complete_verification(case_id=case_id, actor_id="orchestrator")
        approved = self.engine.approve_case(
            case_id=case_id, actor_id="legal_bob", comment="Revised cap approved."
        ).case
        self.assertEqual(approved.state, CaseState.APPROVED)

    def test_illegal_state_jumps_and_preconditions_blocked(self) -> None:
        case = self.engine.create_case(title="Guardrail Test", actor_id="alice").case

        # Cannot ingest without any registered document.
        with self.assertRaises(PreconditionFailedError):
            self.engine.start_ingesting(case_id=case.case_id, actor_id="orchestrator")

        # Cannot skip directly to VERIFYING / APPROVED / SIGNING / ARCHIVED / PAUSED.
        with self.assertRaises(InvalidTransitionError):
            self.engine.start_verifying(
                case_id=case.case_id,
                task_specs=[SubTaskSpec(task_type="diff")],
                actor_id="orchestrator",
            )
        with self.assertRaises(InvalidTransitionError):
            self.engine.approve_case(case_id=case.case_id, actor_id="legal_bob")
        with self.assertRaises(InvalidTransitionError):
            self.engine.start_signing(case_id=case.case_id, actor_id="esign")
        with self.assertRaises(InvalidTransitionError):
            self.engine.archive_case(case_id=case.case_id, actor_id="archive")
        with self.assertRaises(InvalidTransitionError):
            self.engine.pause_case(case_id=case.case_id, actor_id="alice")

        # Cannot complete_verification while a subtask is still PENDING or FAILED.
        case_id, epoch, subtask_ids = self._advance_to_verifying(
            ("diff_compare", "clause_review")
        )
        with self.assertRaises(PreconditionFailedError):
            self.engine.complete_verification(case_id=case_id, actor_id="orchestrator")

        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=subtask_ids[0],
            expected_epoch=epoch,
            status=SubTaskStatus.COMPLETED,
            result={"ok": True},
            actor_id="worker_1",
        )
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=subtask_ids[1],
            expected_epoch=epoch,
            status=SubTaskStatus.FAILED,
            result={"error": "upstream timeout"},
            actor_id="worker_2",
        )
        with self.assertRaises(PreconditionFailedError):
            self.engine.complete_verification(case_id=case_id, actor_id="orchestrator")

        # Retrying only the failed task_type unblocks complete_verification.
        retry_batch = self.engine.dispatch_subtasks(
            case_id=case_id,
            task_specs=[SubTaskSpec(task_type="clause_review")],
            actor_id="orchestrator",
        )
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=retry_batch.subtasks[0].subtask_id,
            expected_epoch=epoch,
            status=SubTaskStatus.COMPLETED,
            result={"ok": True},
            actor_id="worker_2",
        )
        completed = self.engine.complete_verification(
            case_id=case_id, actor_id="orchestrator"
        ).case
        self.assertEqual(completed.state, CaseState.REVIEW_PENDING)

    def test_pause_and_resume_preserves_completed_and_aborts_inflight(self) -> None:
        case_id, epoch, (sid_done, sid_running) = self._advance_to_verifying(
            ("diff_compare", "clause_review")
        )
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=sid_done,
            expected_epoch=epoch,
            status=SubTaskStatus.COMPLETED,
            result={"hunks": 2},
            actor_id="worker_diff",
        )
        self.engine.start_subtask(
            case_id=case_id,
            subtask_id=sid_running,
            expected_epoch=epoch,
            actor_id="worker_clause",
        )

        paused = self.engine.pause_case(
            case_id=case_id, actor_id="user_alice", reason="waiting for CFO input"
        ).case
        self.assertEqual(paused.state, CaseState.PAUSED)
        self.assertEqual(paused.paused_from_state, CaseState.VERIFYING)
        self.assertEqual(paused.epoch, epoch + 1)

        subtasks_by_id = {
            s.subtask_id: s for s in self.engine.list_subtasks(case_id)
        }
        self.assertEqual(subtasks_by_id[sid_done].status, SubTaskStatus.COMPLETED)
        self.assertTrue(subtasks_by_id[sid_done].is_valid)
        self.assertEqual(
            subtasks_by_id[sid_running].status, SubTaskStatus.ABORTED_STALE
        )
        self.assertFalse(subtasks_by_id[sid_running].is_valid)

        resumed = self.engine.resume_case(case_id=case_id, actor_id="user_alice").case
        self.assertEqual(resumed.state, CaseState.VERIFYING)
        self.assertIsNone(resumed.paused_from_state)
        self.assertEqual(resumed.epoch, paused.epoch + 1)

        # Cannot complete_verification until aborted clause_review is re-dispatched & completed.
        with self.assertRaises(PreconditionFailedError):
            self.engine.complete_verification(case_id=case_id, actor_id="orchestrator")

        redispatched = self.engine.dispatch_subtasks(
            case_id=case_id,
            task_specs=[SubTaskSpec(task_type="clause_review")],
            actor_id="orchestrator",
            expected_epoch=resumed.epoch,
        )
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=redispatched.subtasks[0].subtask_id,
            expected_epoch=resumed.epoch,
            status=SubTaskStatus.COMPLETED,
            result={"clauses_checked": 14},
            actor_id="worker_clause",
        )
        review_case = self.engine.complete_verification(
            case_id=case_id, actor_id="orchestrator"
        ).case
        self.assertEqual(review_case.state, CaseState.REVIEW_PENDING)

    def test_pause_and_resume_in_review_pending_keeps_evidence_valid(self) -> None:
        case_id, epoch, (sid,) = self._advance_to_verifying(("diff_compare",))
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=sid,
            expected_epoch=epoch,
            status=SubTaskStatus.COMPLETED,
            result={"hunks": 0},
            actor_id="worker_diff",
        )
        self.engine.complete_verification(case_id=case_id, actor_id="orchestrator")

        paused = self.engine.pause_case(case_id=case_id, actor_id="legal_bob").case
        self.assertEqual(paused.state, CaseState.PAUSED)
        self.assertEqual(paused.paused_from_state, CaseState.REVIEW_PENDING)

        resumed = self.engine.resume_case(case_id=case_id, actor_id="legal_bob").case
        self.assertEqual(resumed.state, CaseState.REVIEW_PENDING)

        # Documents did not change while paused, so approval still succeeds.
        approved = self.engine.approve_case(
            case_id=case_id, actor_id="legal_bob", comment="Approved after pause."
        ).case
        self.assertEqual(approved.state, CaseState.APPROVED)

    def test_two_phase_cooperative_cancellation_and_force_finalize(self) -> None:
        case_id, epoch, (sid_1, sid_2) = self._advance_to_verifying(
            ("diff_compare", "clause_review")
        )
        self.engine.start_subtask(
            case_id=case_id,
            subtask_id=sid_1,
            expected_epoch=epoch,
            actor_id="worker_1",
        )

        cancelling = self.engine.request_cancel(
            case_id=case_id,
            actor_id="user_alice",
            reason="deal withdrawn",
        ).case
        self.assertEqual(cancelling.state, CaseState.CANCELLING)
        self.assertEqual(cancelling.epoch, epoch + 1)
        self.assertEqual(cancelling.cancel_reason, "deal withdrawn")

        subtasks = {s.subtask_id: s for s in self.engine.list_subtasks(case_id)}
        self.assertEqual(subtasks[sid_1].status, SubTaskStatus.CANCEL_REQUESTED)
        self.assertEqual(subtasks[sid_2].status, SubTaskStatus.CANCEL_REQUESTED)

        # Non-forced finalize blocked while subtasks haven't acknowledged.
        with self.assertRaises(PreconditionFailedError):
            self.engine.finalize_cancel(
                case_id=case_id, actor_id="coordinator", force=False
            )

        # Acknowledge first subtask, still blocked by second.
        ack1 = self.engine.acknowledge_subtask_cancel(
            case_id=case_id,
            subtask_id=sid_1,
            actor_id="worker_1",
            note="aborted cleanly",
        )
        self.assertEqual(ack1.subtask.status, SubTaskStatus.CANCELED)
        with self.assertRaises(PreconditionFailedError):
            self.engine.finalize_cancel(
                case_id=case_id, actor_id="coordinator", force=False
            )

        # Acknowledge second subtask -> non-forced finalize succeeds.
        self.engine.acknowledge_subtask_cancel(
            case_id=case_id, subtask_id=sid_2, actor_id="worker_2"
        )
        canceled = self.engine.finalize_cancel(
            case_id=case_id, actor_id="coordinator", force=False
        ).case
        self.assertEqual(canceled.state, CaseState.CANCELED)
        self.assertEqual(canceled.epoch, cancelling.epoch + 1)

        # Terminal CANCELED rejects further transitions.
        with self.assertRaises(InvalidTransitionError):
            self.engine.resume_case(case_id=case_id, actor_id="user_alice")

    def test_force_cancel_and_auto_finalize_from_draft(self) -> None:
        # 1) Force finalize when worker is hung.
        case_id, _, (sid,) = self._advance_to_verifying(("diff_compare",))
        self.engine.request_cancel(
            case_id=case_id, actor_id="user_alice", reason="timeout"
        )
        canceled = self.engine.finalize_cancel(
            case_id=case_id, actor_id="coordinator", force=True
        ).case
        self.assertEqual(canceled.state, CaseState.CANCELED)
        subtask = self.engine.list_subtasks(case_id)[0]
        self.assertEqual(subtask.status, SubTaskStatus.CANCELED)
        self.assertEqual(subtask.invalidation_reason, "force_canceled")

        # 2) Auto-finalize from DRAFT with no active subtasks.
        draft = self.engine.create_case(title="Empty Draft", actor_id="alice").case
        auto = self.engine.request_cancel(
            case_id=draft.case_id,
            actor_id="alice",
            reason="created by mistake",
            auto_finalize_if_drained=True,
        ).case
        self.assertEqual(auto.state, CaseState.CANCELED)
        events = [e.event_type for e in self.engine.list_audit_events(draft.case_id)]
        self.assertIn(AuditEventType.CANCEL_REQUESTED, events)
        self.assertIn(AuditEventType.CANCEL_FINALIZED, events)


if __name__ == "__main__":
    unittest.main()
