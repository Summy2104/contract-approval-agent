"""Tests for monotonic epoch fencing and rejection/auditing of stale write-backs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contract_agent.domain import (
    AuditEventType,
    CaseState,
    StaleEpochError,
    SubTaskSpec,
    SubTaskStatus,
)
from contract_agent.state_machine import StateMachineEngine


class TestEpochAndStaleWrites(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.engine = StateMachineEngine(Path(self._tmpdir.name) / "epoch.db")

    def tearDown(self) -> None:
        self.engine.close()
        self._tmpdir.cleanup()

    def _setup_verifying_case(self) -> tuple[str, int, str]:
        case = self.engine.create_case(title="Epoch Test", actor_id="alice").case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="contract_v1.txt",
            content=b"Contract v1 body.",
            actor_id="alice",
        )
        self.engine.start_ingesting(case_id=case.case_id, actor_id="orch")
        batch = self.engine.start_verifying(
            case_id=case.case_id,
            task_specs=[SubTaskSpec(task_type="clause_review")],
            actor_id="orch",
        )
        return case.case_id, batch.case.epoch, batch.subtasks[0].subtask_id

    def test_stale_worker_writeback_rejected_after_pause_and_audited(self) -> None:
        case_id, old_epoch, subtask_id = self._setup_verifying_case()
        self.engine.start_subtask(
            case_id=case_id,
            subtask_id=subtask_id,
            expected_epoch=old_epoch,
            actor_id="worker_slow",
        )

        # User pauses the case -> epoch increments and in-flight subtask is aborted.
        paused = self.engine.pause_case(case_id=case_id, actor_id="alice").case
        self.assertEqual(paused.epoch, old_epoch + 1)

        # Delayed worker finishes and tries to write back with old_epoch.
        with self.assertRaises(StaleEpochError) as ctx:
            self.engine.submit_subtask_result(
                case_id=case_id,
                subtask_id=subtask_id,
                expected_epoch=old_epoch,
                status=SubTaskStatus.COMPLETED,
                result={"verdict": "clean"},
                actor_id="worker_slow",
            )
        self.assertEqual(ctx.exception.expected_epoch, old_epoch)
        self.assertEqual(ctx.exception.actual_epoch, paused.epoch)
        self.assertEqual(ctx.exception.subtask_id, subtask_id)

        # Verify subtask was NOT overwritten and STALE_WRITE_REJECTED was persisted.
        subtask = self.engine.list_subtasks(case_id)[0]
        self.assertEqual(subtask.status, SubTaskStatus.ABORTED_STALE)
        self.assertIsNone(subtask.result)

        stale_events = [
            e
            for e in self.engine.list_audit_events(case_id)
            if e.event_type == AuditEventType.STALE_WRITE_REJECTED
        ]
        self.assertEqual(len(stale_events), 1)
        self.assertEqual(stale_events[0].detail["expected_epoch"], old_epoch)
        self.assertEqual(stale_events[0].detail["actual_case_epoch"], paused.epoch)
        self.assertEqual(stale_events[0].detail["subtask_id"], subtask_id)

    def test_stale_worker_still_rejected_after_pause_then_resume(self) -> None:
        case_id, epoch_1, old_subtask_id = self._setup_verifying_case()
        self.engine.start_subtask(
            case_id=case_id,
            subtask_id=old_subtask_id,
            expected_epoch=epoch_1,
            actor_id="worker_old",
        )

        # Pause (epoch_1 + 1) then resume (epoch_1 + 2), back in VERIFYING!
        self.engine.pause_case(case_id=case_id, actor_id="alice")
        resumed = self.engine.resume_case(case_id=case_id, actor_id="alice").case
        self.assertEqual(resumed.state, CaseState.VERIFYING)
        self.assertEqual(resumed.epoch, epoch_1 + 2)

        # Even though the case is back in VERIFYING, old worker from epoch_1 is fenced out.
        with self.assertRaises(StaleEpochError):
            self.engine.submit_subtask_result(
                case_id=case_id,
                subtask_id=old_subtask_id,
                expected_epoch=epoch_1,
                status=SubTaskStatus.COMPLETED,
                result={"stale": True},
                actor_id="worker_old",
            )

        # Even if a buggy worker tries passing the *new* epoch for the *old* subtask_id,
        # subtask.epoch != expected_epoch ALSO blocks it!
        with self.assertRaises(StaleEpochError):
            self.engine.submit_subtask_result(
                case_id=case_id,
                subtask_id=old_subtask_id,
                expected_epoch=resumed.epoch,
                status=SubTaskStatus.COMPLETED,
                result={"spoofed_epoch": True},
                actor_id="worker_old",
            )

        # Fresh subtask dispatched at resumed.epoch succeeds cleanly.
        fresh = self.engine.dispatch_subtasks(
            case_id=case_id,
            task_specs=[SubTaskSpec(task_type="clause_review")],
            actor_id="orch",
            expected_epoch=resumed.epoch,
        ).subtasks[0]
        outcome = self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=fresh.subtask_id,
            expected_epoch=resumed.epoch,
            status=SubTaskStatus.COMPLETED,
            result={"fresh": True},
            actor_id="worker_new",
        )
        self.assertEqual(outcome.subtask.status, SubTaskStatus.COMPLETED)
        self.assertTrue(outcome.subtask.is_valid)

    def test_stale_worker_rejected_after_cancel_request_and_doc_change(self) -> None:
        # Scenario A: Cancel requested before worker starts or submits.
        case_id, epoch, subtask_id = self._setup_verifying_case()
        self.engine.request_cancel(case_id=case_id, actor_id="alice", reason="stop")

        with self.assertRaises(StaleEpochError):
            self.engine.start_subtask(
                case_id=case_id,
                subtask_id=subtask_id,
                expected_epoch=epoch,
                actor_id="worker_1",
            )
        with self.assertRaises(StaleEpochError):
            self.engine.submit_subtask_result(
                case_id=case_id,
                subtask_id=subtask_id,
                expected_epoch=epoch,
                status=SubTaskStatus.COMPLETED,
                result={"ignored": True},
                actor_id="worker_1",
            )

        # Scenario B: Document replaced while worker is running.
        case_id2, epoch2, subtask_id2 = self._setup_verifying_case()
        self.engine.register_document(
            case_id=case_id2,
            doc_role="main_contract",
            filename="contract_v2.txt",
            content=b"Contract v2 body with altered fee.",
            actor_id="alice",
        )
        with self.assertRaises(StaleEpochError):
            self.engine.submit_subtask_result(
                case_id=case_id2,
                subtask_id=subtask_id2,
                expected_epoch=epoch2,
                status=SubTaskStatus.COMPLETED,
                result={"old_doc_result": True},
                actor_id="worker_old",
            )

    def test_case_level_optimistic_epoch_guard(self) -> None:
        case_id, epoch, subtask_id = self._setup_verifying_case()
        self.engine.submit_subtask_result(
            case_id=case_id,
            subtask_id=subtask_id,
            expected_epoch=epoch,
            status=SubTaskStatus.COMPLETED,
            result={"ok": True},
            actor_id="worker",
        )
        self.engine.complete_verification(case_id=case_id, actor_id="orch")

        # Stale caller passes outdated epoch when attempting to approve.
        with self.assertRaises(StaleEpochError):
            self.engine.approve_case(
                case_id=case_id,
                actor_id="legal_bob",
                expected_epoch=epoch - 1,
            )
        self.assertEqual(self.engine.get_case(case_id).state, CaseState.REVIEW_PENDING)


if __name__ == "__main__":
    unittest.main()
