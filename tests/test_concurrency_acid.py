"""Multi-threaded concurrency, race condition, and WAL durability tests."""

from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from contract_agent.domain import (
    AuditEventType,
    CaseState,
    InvalidTransitionError,
    StaleEpochError,
    SubTaskSpec,
    SubTaskStatus,
)
from contract_agent.state_machine import StateMachineEngine


class TestConcurrencyAcid(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "concurrent.db"
        self.engine = StateMachineEngine(self.db_path)

    def tearDown(self) -> None:
        self.engine.close()
        self._tmpdir.cleanup()

    def test_concurrent_idempotent_case_creation_produces_single_case(self) -> None:
        num_threads = 16
        barrier = threading.Barrier(num_threads)

        def worker(_idx: int) -> tuple[str, bool]:
            barrier.wait()
            res = self.engine.create_case(
                title="Concurrent Idempotent Deal",
                actor_id="gateway",
                idempotency_key="idem-burst-001",
            )
            return res.case.case_id, res.idempotent_replay

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            results = list(pool.map(worker, range(num_threads)))

        case_ids = {cid for cid, _ in results}
        fresh_count = sum(1 for _, replay in results if not replay)
        replay_count = sum(1 for _, replay in results if replay)

        self.assertEqual(len(case_ids), 1)
        self.assertEqual(fresh_count, 1)
        self.assertEqual(replay_count, num_threads - 1)

        only_case_id = next(iter(case_ids))
        self.assertEqual(len(self.engine.list_audit_events(only_case_id)), 1)

    def test_concurrent_competing_transitions_have_exactly_one_winner(self) -> None:
        case = self.engine.create_case(title="Race Decision", actor_id="alice").case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="deal.txt",
            content=b"Synthetic deal contract.",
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
        reviewed = self.engine.complete_verification(
            case_id=case.case_id, actor_id="orch"
        ).case
        target_epoch = reviewed.epoch

        actions = [
            "approve",
            "approve",
            "approve",
            "reject",
            "reject",
            "reject",
            "pause",
            "pause",
            "pause",
            "cancel",
            "cancel",
            "cancel",
        ]
        barrier = threading.Barrier(len(actions))

        def compete(action: str) -> tuple[str, str]:
            barrier.wait()
            try:
                if action == "approve":
                    self.engine.approve_case(
                        case_id=case.case_id,
                        actor_id="legal_approver",
                        expected_epoch=target_epoch,
                    )
                elif action == "reject":
                    self.engine.reject_case(
                        case_id=case.case_id,
                        actor_id="legal_rejector",
                        reason="too risky",
                        expected_epoch=target_epoch,
                    )
                elif action == "pause":
                    self.engine.pause_case(
                        case_id=case.case_id,
                        actor_id="ops_pauser",
                        expected_epoch=target_epoch,
                    )
                else:
                    self.engine.request_cancel(
                        case_id=case.case_id,
                        actor_id="deal_canceller",
                        expected_epoch=target_epoch,
                    )
                return (action, "WON")
            except (InvalidTransitionError, StaleEpochError) as exc:
                return (action, type(exc).__name__)

        with ThreadPoolExecutor(max_workers=len(actions)) as pool:
            outcomes = list(pool.map(compete, actions))

        winners = [a for a, status in outcomes if status == "WON"]
        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner, got: {outcomes}")

        final_case = self.engine.get_case(case.case_id)
        expected_state = {
            "approve": CaseState.APPROVED,
            "reject": CaseState.REJECTED,
            "pause": CaseState.PAUSED,
            "cancel": CaseState.CANCELLING,
        }[winners[0]]
        self.assertEqual(final_case.state, expected_state)

    def test_parallel_subtask_completions_without_busy_errors(self) -> None:
        case = self.engine.create_case(title="Parallel Subtasks", actor_id="alice").case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="long_msa.txt",
            content=b"Long synthetic MSA.",
            actor_id="alice",
        )
        self.engine.start_ingesting(case_id=case.case_id, actor_id="orch")
        specs = [SubTaskSpec(task_type=f"clause_chunk_{i}") for i in range(10)]
        batch = self.engine.start_verifying(
            case_id=case.case_id, task_specs=specs, actor_id="orch"
        )
        epoch = batch.case.epoch
        barrier = threading.Barrier(len(specs))

        def run_subtask(subtask_id: str) -> str:
            barrier.wait()
            self.engine.start_subtask(
                case_id=case.case_id,
                subtask_id=subtask_id,
                expected_epoch=epoch,
                actor_id="worker_pool",
            )
            res = self.engine.submit_subtask_result(
                case_id=case.case_id,
                subtask_id=subtask_id,
                expected_epoch=epoch,
                status=SubTaskStatus.COMPLETED,
                result={"chunk_ok": True},
                actor_id="worker_pool",
            )
            return res.subtask.status.value

        with ThreadPoolExecutor(max_workers=len(specs)) as pool:
            statuses = list(
                pool.map(run_subtask, [s.subtask_id for s in batch.subtasks])
            )

        self.assertEqual(statuses, [SubTaskStatus.COMPLETED.value] * len(specs))
        reviewed = self.engine.complete_verification(
            case_id=case.case_id, actor_id="orch"
        ).case
        self.assertEqual(reviewed.state, CaseState.REVIEW_PENDING)

    def test_workers_racing_against_document_replacement_never_corrupt_new_bundle(
        self,
    ) -> None:
        case = self.engine.create_case(title="Doc Race", actor_id="alice").case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="v1.txt",
            content=b"Version 1 content.",
            actor_id="alice",
        )
        self.engine.start_ingesting(case_id=case.case_id, actor_id="orch")
        specs = [SubTaskSpec(task_type=f"check_{i}") for i in range(8)]
        batch = self.engine.start_verifying(
            case_id=case.case_id, task_specs=specs, actor_id="orch"
        )
        old_epoch = batch.case.epoch
        barrier = threading.Barrier(len(specs) + 1)

        def worker_submit(subtask_id: str) -> str:
            barrier.wait()
            try:
                self.engine.submit_subtask_result(
                    case_id=case.case_id,
                    subtask_id=subtask_id,
                    expected_epoch=old_epoch,
                    status=SubTaskStatus.COMPLETED,
                    result={"from_old_epoch": True},
                    actor_id="worker",
                )
                return "COMPLETED"
            except StaleEpochError:
                return "FENCED"

        def doc_updater() -> str:
            barrier.wait()
            self.engine.register_document(
                case_id=case.case_id,
                doc_role="main_contract",
                filename="v2.txt",
                content=b"Version 2 content with changed pricing.",
                actor_id="alice",
            )
            return "UPDATED"

        with ThreadPoolExecutor(max_workers=len(specs) + 1) as pool:
            worker_futs = [
                pool.submit(worker_submit, s.subtask_id) for s in batch.subtasks
            ]
            doc_fut = pool.submit(doc_updater)
            worker_outcomes = [f.result() for f in worker_futs]
            self.assertEqual(doc_fut.result(), "UPDATED")

        # After document update finishes, invariants MUST hold regardless of thread interleaving:
        final_case = self.engine.get_case(case.case_id)
        self.assertEqual(final_case.state, CaseState.INGESTING)
        self.assertEqual(final_case.epoch, old_epoch + 1)

        # ZERO subtasks may remain valid for the old bundle!
        valid_subtasks = self.engine.list_subtasks(case.case_id, valid_only=True)
        self.assertEqual(valid_subtasks, [])

        # Every fenced worker produced a STALE_WRITE_REJECTED audit event.
        fenced_count = sum(1 for o in worker_outcomes if o == "FENCED")
        stale_audits = [
            e
            for e in self.engine.list_audit_events(case.case_id)
            if e.event_type == AuditEventType.STALE_WRITE_REJECTED
        ]
        self.assertEqual(len(stale_audits), fenced_count)

    def test_wal_durability_across_engine_restart(self) -> None:
        case = self.engine.create_case(
            title="Restart Durability",
            actor_id="alice",
            idempotency_key="idem-persist-1",
        ).case
        self.engine.register_document(
            case_id=case.case_id,
            doc_role="main_contract",
            filename="persist.txt",
            content=b"Persistent contract text.",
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
            result={"diff_hunks": 1},
            actor_id="worker",
        )
        self.engine.close()

        # Reopen fresh engine pointing to the same SQLite WAL database.
        reopened = StateMachineEngine(self.db_path)
        try:
            restored = reopened.get_case(case.case_id)
            self.assertEqual(restored.state, CaseState.VERIFYING)
            self.assertEqual(restored.epoch, batch.case.epoch)

            # Idempotency key survived restart.
            replay = reopened.create_case(
                title="Restart Durability",
                actor_id="alice",
                idempotency_key="idem-persist-1",
            )
            self.assertTrue(replay.idempotent_replay)
            self.assertEqual(replay.case.case_id, case.case_id)

            # Can seamlessly continue workflow after restart.
            reviewed = reopened.complete_verification(
                case_id=case.case_id, actor_id="orch"
            ).case
            self.assertEqual(reviewed.state, CaseState.REVIEW_PENDING)
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
