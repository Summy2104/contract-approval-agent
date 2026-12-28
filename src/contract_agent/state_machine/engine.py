"""ACID SQLite (WAL) Contract Approval State Machine Engine (v0.1).

Provides:
- Forward lifecycle transitions:
  DRAFT -> INGESTING -> VERIFYING -> REVIEW_PENDING -> APPROVED -> SIGNING -> ARCHIVED
  (with REVIEW_PENDING -> REJECTED -> INGESTING revision loop)
- Reverse control states:
  PAUSED (pause/resume with epoch fencing and paused-state restoration)
  CANCELLING -> CANCELED (two-phase cooperative cancellation with subtask draining)
- Monotonic epoch fencing to reject delayed/stale async subtask write-backs
  while auditing every rejected stale write.
- Document SHA-256 fingerprinting and deterministic bundle hashing with automatic
  cascade invalidation of subtasks/evidence and state rollback on content change.
- Stripe-style external idempotency keys persisted atomically in the same ACID
  transaction as the business state mutation.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contract_agent.domain.errors import (
    CaseNotFoundError,
    DocumentMutationNotAllowedError,
    IdempotencyConflictError,
    InvalidTransitionError,
    PreconditionFailedError,
    StaleEpochError,
    SubTaskNotFoundError,
)
from contract_agent.domain.models import (
    AuditEvent,
    CaseMutationResult,
    ContractCase,
    DocumentRecord,
    DocumentRegistrationResult,
    SubTaskBatchResult,
    SubTaskMutationResult,
    SubTaskRecord,
    SubTaskSpec,
)
from contract_agent.domain.states import (
    ACTIVE_SUBTASK_STATUSES,
    CANCELLABLE_STATES,
    DOCUMENT_LOCKED_STATES,
    DRAIN_BLOCKING_SUBTASK_STATUSES,
    PAUSABLE_STATES,
    ROLLBACK_TO_INGESTING_ON_DOC_CHANGE,
    AuditEventType,
    CaseState,
    SubTaskStatus,
    is_transition_allowed,
)
from contract_agent.state_machine.db import SQLiteDatabase

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _request_hash(operation: str, params: dict[str, Any]) -> str:
    return _sha256_hex(
        _canonical_json({"operation": operation, "params": params}).encode("utf-8")
    )


def _compute_doc_bundle_hash(active_docs: Sequence[DocumentRecord]) -> str | None:
    if not active_docs:
        return None
    canonical = [
        {"doc_role": doc.doc_role, "sha256": doc.sha256}
        for doc in sorted(active_docs, key=lambda d: d.doc_role)
    ]
    return _sha256_hex(_canonical_json(canonical).encode("utf-8"))


class StateMachineEngine:
    """Deterministic ACID state machine backed by SQLite (WAL)."""

    def __init__(
        self,
        db: SQLiteDatabase | str | Path,
        *,
        busy_timeout_ms: int = 5000,
    ) -> None:
        if isinstance(db, SQLiteDatabase):
            self._db = db
            self._owns_db = False
        else:
            self._db = SQLiteDatabase(db, busy_timeout_ms=busy_timeout_ms)
            self._owns_db = True

    @property
    def db(self) -> SQLiteDatabase:
        return self._db

    def close(self) -> None:
        if self._owns_db:
            self._db.close()

    def __enter__(self) -> StateMachineEngine:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Internal row mapping & low-level transaction helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_case(row: sqlite3.Row) -> ContractCase:
        paused_from = row["paused_from_state"]
        return ContractCase(
            case_id=row["case_id"],
            title=row["title"],
            state=CaseState(row["state"]),
            epoch=int(row["epoch"]),
            doc_revision=int(row["doc_revision"]),
            doc_bundle_hash=row["doc_bundle_hash"],
            paused_from_state=CaseState(paused_from) if paused_from else None,
            needs_reingest=bool(row["needs_reingest"]),
            cancel_reason=row["cancel_reason"],
            approved_by=row["approved_by"],
            approved_at=row["approved_at"],
            approval_comment=row["approval_comment"],
            rejection_reason=row["rejection_reason"],
            signing_external_ref=row["signing_external_ref"],
            archive_ref=row["archive_ref"],
            metadata=json.loads(row["metadata_json"]),
            created_by=row["created_by"],
            updated_by=row["updated_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_document(row: sqlite3.Row) -> DocumentRecord:
        return DocumentRecord(
            doc_id=row["doc_id"],
            case_id=row["case_id"],
            doc_role=row["doc_role"],
            filename=row["filename"],
            sha256=row["sha256"],
            byte_size=int(row["byte_size"]),
            version=int(row["version"]),
            is_active=bool(row["is_active"]),
            registered_by=row["registered_by"],
            registered_at=row["registered_at"],
        )

    @staticmethod
    def _row_to_subtask(row: sqlite3.Row) -> SubTaskRecord:
        result_raw = row["result_json"]
        return SubTaskRecord(
            subtask_id=row["subtask_id"],
            case_id=row["case_id"],
            task_type=row["task_type"],
            status=SubTaskStatus(row["status"]),
            epoch=int(row["epoch"]),
            doc_bundle_hash=row["doc_bundle_hash"],
            required=bool(row["required"]),
            is_valid=bool(row["is_valid"]),
            payload=json.loads(row["payload_json"]),
            result=json.loads(result_raw) if result_raw is not None else None,
            invalidation_reason=row["invalidation_reason"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_audit(row: sqlite3.Row) -> AuditEvent:
        from_s = row["from_state"]
        to_s = row["to_state"]
        return AuditEvent(
            event_id=int(row["event_id"]),
            case_id=row["case_id"],
            event_type=AuditEventType(row["event_type"]),
            actor_id=row["actor_id"],
            epoch=int(row["epoch"]),
            from_state=CaseState(from_s) if from_s else None,
            to_state=CaseState(to_s) if to_s else None,
            detail=json.loads(row["detail_json"]),
            created_at=row["created_at"],
        )

    def _fetch_case(self, conn: sqlite3.Connection, case_id: str) -> ContractCase:
        row = conn.execute(
            "SELECT * FROM cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        if row is None:
            raise CaseNotFoundError(case_id)
        return self._row_to_case(row)

    def _fetch_subtask(
        self, conn: sqlite3.Connection, case_id: str, subtask_id: str
    ) -> SubTaskRecord:
        row = conn.execute(
            "SELECT * FROM subtasks WHERE case_id = ? AND subtask_id = ?",
            (case_id, subtask_id),
        ).fetchone()
        if row is None:
            raise SubTaskNotFoundError(case_id, subtask_id)
        return self._row_to_subtask(row)

    def _fetch_active_documents(
        self, conn: sqlite3.Connection, case_id: str
    ) -> list[DocumentRecord]:
        rows = conn.execute(
            """
            SELECT * FROM documents
            WHERE case_id = ? AND is_active = 1
            ORDER BY doc_role ASC
            """,
            (case_id,),
        ).fetchall()
        return [self._row_to_document(r) for r in rows]

    @staticmethod
    def _record_audit(
        conn: sqlite3.Connection,
        *,
        case_id: str,
        event_type: AuditEventType,
        actor_id: str,
        epoch: int,
        from_state: CaseState | None = None,
        to_state: CaseState | None = None,
        detail: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_events (
                case_id, event_type, actor_id, epoch,
                from_state, to_state, detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                event_type.value,
                actor_id,
                epoch,
                from_state.value if from_state else None,
                to_state.value if to_state else None,
                _canonical_json(detail or {}),
                created_at or _utc_now(),
            ),
        )

    @staticmethod
    def _check_idempotency(
        conn: sqlite3.Connection,
        idempotency_key: str | None,
        operation: str,
        req_hash: str,
    ) -> dict[str, Any] | None:
        if idempotency_key is None:
            return None
        if not idempotency_key.strip():
            raise ValueError("idempotency_key must not be empty or whitespace")
        row = conn.execute(
            """
            SELECT operation, request_hash, response_json
            FROM idempotency_keys
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["request_hash"] != req_hash:
            raise IdempotencyConflictError(
                idempotency_key=idempotency_key,
                existing_operation=row["operation"],
                attempted_operation=operation,
            )
        return json.loads(row["response_json"])

    @staticmethod
    def _store_idempotency(
        conn: sqlite3.Connection,
        *,
        idempotency_key: str | None,
        operation: str,
        req_hash: str,
        case_id: str | None,
        response_dict: dict[str, Any],
        created_at: str,
    ) -> None:
        if idempotency_key is None:
            return
        conn.execute(
            """
            INSERT INTO idempotency_keys (
                idempotency_key, operation, request_hash,
                case_id, response_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                idempotency_key,
                operation,
                req_hash,
                case_id,
                _canonical_json(response_dict),
                created_at,
            ),
        )

    def _enforce_expected_epoch(
        self,
        conn: sqlite3.Connection,
        case: ContractCase,
        *,
        expected_epoch: int | None,
        actor_id: str,
        operation: str,
        subtask_id: str | None = None,
    ) -> None:
        if expected_epoch is None or case.epoch == expected_epoch:
            return
        # Persist STALE_WRITE_REJECTED audit event without mutating business state.
        self._record_audit(
            conn,
            case_id=case.case_id,
            event_type=AuditEventType.STALE_WRITE_REJECTED,
            actor_id=actor_id,
            epoch=case.epoch,
            from_state=case.state,
            to_state=case.state,
            detail={
                "operation": operation,
                "expected_epoch": expected_epoch,
                "actual_epoch": case.epoch,
                "subtask_id": subtask_id,
            },
        )
        conn.execute("COMMIT")
        raise StaleEpochError(
            case_id=case.case_id,
            expected_epoch=expected_epoch,
            actual_epoch=case.epoch,
            subtask_id=subtask_id,
            reason=f"operation '{operation}' targeted outdated epoch",
        )

    def _assert_verification_evidence_ready(
        self, conn: sqlite3.Connection, case: ContractCase
    ) -> None:
        if not case.doc_bundle_hash:
            raise PreconditionFailedError(
                case.case_id,
                "no active documents registered for verification",
            )

        blocking_rows = conn.execute(
            """
            SELECT subtask_id, task_type, status FROM subtasks
            WHERE case_id = ? AND status IN (?, ?, ?)
            """,
            (
                case.case_id,
                SubTaskStatus.PENDING.value,
                SubTaskStatus.RUNNING.value,
                SubTaskStatus.CANCEL_REQUESTED.value,
            ),
        ).fetchall()
        if blocking_rows:
            blocking_desc = [
                f"{r['task_type']}({r['status']})" for r in blocking_rows
            ]
            raise PreconditionFailedError(
                case.case_id,
                f"active subtasks still unfinished: {', '.join(blocking_desc)}",
            )

        rows = conn.execute(
            """
            SELECT * FROM subtasks
            WHERE case_id = ? AND doc_bundle_hash = ? AND required = 1
            ORDER BY rowid ASC
            """,
            (case.case_id, case.doc_bundle_hash),
        ).fetchall()
        if not rows:
            raise PreconditionFailedError(
                case.case_id,
                "no required verification subtasks found for current document bundle",
            )

        latest_by_type: dict[str, sqlite3.Row] = {}
        for row in rows:
            latest_by_type[row["task_type"]] = row

        incomplete: list[str] = []
        for task_type, latest in latest_by_type.items():
            if (
                latest["status"] != SubTaskStatus.COMPLETED.value
                or int(latest["is_valid"]) != 1
            ):
                incomplete.append(
                    f"{task_type}(status={latest['status']},valid={latest['is_valid']})"
                )
        if incomplete:
            raise PreconditionFailedError(
                case.case_id,
                "required verification subtasks not validly completed for current "
                f"doc_bundle_hash: {', '.join(incomplete)}",
            )

    def _insert_subtasks(
        self,
        conn: sqlite3.Connection,
        *,
        case: ContractCase,
        task_specs: Sequence[SubTaskSpec],
        actor_id: str,
        now: str,
    ) -> tuple[SubTaskRecord, ...]:
        if not task_specs:
            raise PreconditionFailedError(
                case.case_id, "at least one SubTaskSpec is required"
            )
        task_types = [s.task_type for s in task_specs]
        if len(set(task_types)) != len(task_types):
            raise ValueError("Duplicate task_type values in a single subtask batch")
        if not case.doc_bundle_hash:
            raise PreconditionFailedError(
                case.case_id, "cannot dispatch subtasks without active documents"
            )
        created: list[SubTaskRecord] = []
        for spec in task_specs:
            subtask_id = f"task_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO subtasks (
                    subtask_id, case_id, task_type, status, epoch,
                    doc_bundle_hash, required, is_valid, payload_json,
                    result_json, invalidation_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, NULL, ?, ?)
                """,
                (
                    subtask_id,
                    case.case_id,
                    spec.task_type,
                    SubTaskStatus.PENDING.value,
                    case.epoch,
                    case.doc_bundle_hash,
                    1 if spec.required else 0,
                    _canonical_json(spec.payload),
                    now,
                    now,
                ),
            )
            self._record_audit(
                conn,
                case_id=case.case_id,
                event_type=AuditEventType.SUBTASK_CREATED,
                actor_id=actor_id,
                epoch=case.epoch,
                from_state=case.state,
                to_state=case.state,
                detail={
                    "subtask_id": subtask_id,
                    "task_type": spec.task_type,
                    "required": spec.required,
                    "doc_bundle_hash": case.doc_bundle_hash,
                },
                created_at=now,
            )
            created.append(self._fetch_subtask(conn, case.case_id, subtask_id))
        return tuple(created)

    # ------------------------------------------------------------------
    # Read APIs (non-blocking WAL snapshots)
    # ------------------------------------------------------------------

    def get_case(self, case_id: str) -> ContractCase:
        with self._db.read_snapshot() as conn:
            return self._fetch_case(conn, case_id)

    def list_documents(
        self, case_id: str, *, active_only: bool = True
    ) -> list[DocumentRecord]:
        with self._db.read_snapshot() as conn:
            self._fetch_case(conn, case_id)
            if active_only:
                return self._fetch_active_documents(conn, case_id)
            rows = conn.execute(
                """
                SELECT * FROM documents
                WHERE case_id = ?
                ORDER BY doc_role ASC, version ASC
                """,
                (case_id,),
            ).fetchall()
            return [self._row_to_document(r) for r in rows]

    def list_subtasks(
        self, case_id: str, *, valid_only: bool = False
    ) -> list[SubTaskRecord]:
        with self._db.read_snapshot() as conn:
            self._fetch_case(conn, case_id)
            if valid_only:
                rows = conn.execute(
                    """
                    SELECT * FROM subtasks
                    WHERE case_id = ? AND is_valid = 1
                    ORDER BY rowid ASC
                    """,
                    (case_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM subtasks
                    WHERE case_id = ?
                    ORDER BY rowid ASC
                    """,
                    (case_id,),
                ).fetchall()
            return [self._row_to_subtask(r) for r in rows]

    def list_audit_events(self, case_id: str) -> list[AuditEvent]:
        with self._db.read_snapshot() as conn:
            self._fetch_case(conn, case_id)
            rows = conn.execute(
                """
                SELECT * FROM audit_events
                WHERE case_id = ?
                ORDER BY event_id ASC
                """,
                (case_id,),
            ).fetchall()
            return [self._row_to_audit(r) for r in rows]

    # ------------------------------------------------------------------
    # Case Creation & Document Registration (with SHA-256 Cascade Invalidation)
    # ------------------------------------------------------------------

    def create_case(
        self,
        *,
        title: str,
        actor_id: str,
        case_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        operation = "create_case"
        req_hash = _request_hash(
            operation,
            {
                "title": title,
                "actor_id": actor_id,
                "case_id": case_id,
                "metadata": metadata or {},
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            resolved_id = case_id or f"case_{uuid.uuid4().hex[:16]}"
            now = _utc_now()
            conn.execute(
                """
                INSERT INTO cases (
                    case_id, title, state, epoch, doc_revision, doc_bundle_hash,
                    paused_from_state, needs_reingest, cancel_reason,
                    approved_by, approved_at, approval_comment, rejection_reason,
                    signing_external_ref, archive_ref, metadata_json,
                    created_by, updated_by, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, 1, 0, NULL,
                    NULL, 0, NULL,
                    NULL, NULL, NULL, NULL,
                    NULL, NULL, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    resolved_id,
                    title,
                    CaseState.DRAFT.value,
                    _canonical_json(metadata or {}),
                    actor_id,
                    actor_id,
                    now,
                    now,
                ),
            )
            self._record_audit(
                conn,
                case_id=resolved_id,
                event_type=AuditEventType.CASE_CREATED,
                actor_id=actor_id,
                epoch=1,
                from_state=None,
                to_state=CaseState.DRAFT,
                detail={"title": title},
                created_at=now,
            )
            case = self._fetch_case(conn, resolved_id)
            result = CaseMutationResult(case=case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=resolved_id,
                response_dict=result.to_dict(),
                created_at=now,
            )
            return result

    def register_document(
        self,
        *,
        case_id: str,
        doc_role: str,
        filename: str,
        actor_id: str,
        content: bytes | None = None,
        sha256: str | None = None,
        byte_size: int | None = None,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> DocumentRegistrationResult:
        """Register or replace a document for ``doc_role``.

        If content SHA-256 matches the currently active document for ``doc_role``,
        the call is a safe no-op (no epoch bump, no invalidation).
        If the hash differs, atomically:
        1. Activates a new document version and recomputes ``doc_bundle_hash``;
        2. Increments ``doc_revision`` and ``epoch``;
        3. Cascade-invalidates all PENDING/RUNNING/COMPLETED subtasks;
        4. Rolls back VERIFYING/REVIEW_PENDING/APPROVED/REJECTED cases to INGESTING,
           or marks PAUSED cases with ``needs_reingest = True``.
        """
        if content is not None:
            resolved_sha = _sha256_hex(content)
            resolved_size = len(content)
            if sha256 is not None and sha256.lower() != resolved_sha:
                raise ValueError("Provided sha256 does not match content bytes")
        else:
            if sha256 is None or byte_size is None:
                raise ValueError(
                    "Provide either content bytes or both sha256 and byte_size"
                )
            resolved_sha = sha256.lower()
            if not _SHA256_RE.match(resolved_sha):
                raise ValueError("sha256 must be a 64-character lowercase hex digest")
            if byte_size < 0:
                raise ValueError("byte_size must be non-negative")
            resolved_size = int(byte_size)

        operation = "register_document"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "doc_role": doc_role,
                "filename": filename,
                "actor_id": actor_id,
                "sha256": resolved_sha,
                "byte_size": resolved_size,
                "expected_epoch": expected_epoch,
            },
        )

        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return DocumentRegistrationResult.from_dict(
                    cached, idempotent_replay=True
                )

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            if case.state in DOCUMENT_LOCKED_STATES:
                raise DocumentMutationNotAllowedError(case_id, case.state)

            now = _utc_now()
            prev_state = case.state

            active_row = conn.execute(
                """
                SELECT * FROM documents
                WHERE case_id = ? AND doc_role = ? AND is_active = 1
                """,
                (case_id, doc_role),
            ).fetchone()

            if active_row is not None and active_row["sha256"] == resolved_sha:
                existing_doc = self._row_to_document(active_row)
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.DOCUMENT_UNCHANGED,
                    actor_id=actor_id,
                    epoch=case.epoch,
                    from_state=case.state,
                    to_state=case.state,
                    detail={
                        "doc_role": doc_role,
                        "doc_id": existing_doc.doc_id,
                        "sha256": resolved_sha,
                        "version": existing_doc.version,
                    },
                    created_at=now,
                )
                result = DocumentRegistrationResult(
                    case=case,
                    document=existing_doc,
                    changed=False,
                    invalidated_subtask_ids=(),
                    previous_state=prev_state,
                    idempotent_replay=False,
                )
                self._store_idempotency(
                    conn,
                    idempotency_key=idempotency_key,
                    operation=operation,
                    req_hash=req_hash,
                    case_id=case_id,
                    response_dict=result.to_dict(),
                    created_at=now,
                )
                return result

            max_ver_row = conn.execute(
                """
                SELECT COALESCE(MAX(version), 0) AS max_ver
                FROM documents
                WHERE case_id = ? AND doc_role = ?
                """,
                (case_id, doc_role),
            ).fetchone()
            next_version = int(max_ver_row["max_ver"]) + 1
            old_sha = active_row["sha256"] if active_row is not None else None

            if active_row is not None:
                conn.execute(
                    "UPDATE documents SET is_active = 0 WHERE doc_id = ?",
                    (active_row["doc_id"],),
                )

            doc_id = f"doc_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO documents (
                    doc_id, case_id, doc_role, filename, sha256,
                    byte_size, version, is_active, registered_by, registered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    doc_id,
                    case_id,
                    doc_role,
                    filename,
                    resolved_sha,
                    resolved_size,
                    next_version,
                    actor_id,
                    now,
                ),
            )

            active_docs = self._fetch_active_documents(conn, case_id)
            new_bundle_hash = _compute_doc_bundle_hash(active_docs)
            new_epoch = case.epoch + 1
            new_doc_revision = case.doc_revision + 1

            # Cascade-invalidate all subtasks that could still be active or used as evidence.
            subtask_rows = conn.execute(
                """
                SELECT subtask_id, status FROM subtasks
                WHERE case_id = ? AND (status IN (?, ?, ?) OR is_valid = 1)
                """,
                (
                    case_id,
                    SubTaskStatus.PENDING.value,
                    SubTaskStatus.RUNNING.value,
                    SubTaskStatus.COMPLETED.value,
                ),
            ).fetchall()

            invalidation_reason = (
                f"document_changed:{doc_role}:"
                f"{old_sha[:8] if old_sha else 'none'}->{resolved_sha[:8]}"
            )
            invalidated_ids: list[str] = []
            for srow in subtask_rows:
                sid = srow["subtask_id"]
                invalidated_ids.append(sid)
                conn.execute(
                    """
                    UPDATE subtasks
                    SET status = ?, is_valid = 0, invalidation_reason = ?, updated_at = ?
                    WHERE subtask_id = ?
                    """,
                    (
                        SubTaskStatus.INVALIDATED.value,
                        invalidation_reason,
                        now,
                        sid,
                    ),
                )

            new_state = case.state
            needs_reingest = 1 if case.needs_reingest else 0
            if case.state in ROLLBACK_TO_INGESTING_ON_DOC_CHANGE:
                new_state = CaseState.INGESTING
            elif case.state == CaseState.PAUSED:
                needs_reingest = 1

            conn.execute(
                """
                UPDATE cases
                SET state = ?,
                    epoch = ?,
                    doc_revision = ?,
                    doc_bundle_hash = ?,
                    needs_reingest = ?,
                    approved_by = NULL,
                    approved_at = NULL,
                    approval_comment = NULL,
                    rejection_reason = NULL,
                    updated_by = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (
                    new_state.value,
                    new_epoch,
                    new_doc_revision,
                    new_bundle_hash,
                    needs_reingest,
                    actor_id,
                    now,
                    case_id,
                ),
            )

            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.DOCUMENT_REGISTERED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=prev_state,
                to_state=new_state,
                detail={
                    "doc_id": doc_id,
                    "doc_role": doc_role,
                    "filename": filename,
                    "version": next_version,
                    "old_sha256": old_sha,
                    "new_sha256": resolved_sha,
                    "doc_bundle_hash": new_bundle_hash,
                },
                created_at=now,
            )

            if invalidated_ids or new_state != prev_state or (
                prev_state == CaseState.PAUSED and needs_reingest == 1
            ):
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.DOCUMENT_CASCADE_INVALIDATED,
                    actor_id=actor_id,
                    epoch=new_epoch,
                    from_state=prev_state,
                    to_state=new_state,
                    detail={
                        "reason": invalidation_reason,
                        "invalidated_subtask_ids": invalidated_ids,
                        "needs_reingest": bool(needs_reingest),
                    },
                    created_at=now,
                )

            if new_state != prev_state:
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.STATE_TRANSITION,
                    actor_id=actor_id,
                    epoch=new_epoch,
                    from_state=prev_state,
                    to_state=new_state,
                    detail={"trigger": "document_cascade_invalidation"},
                    created_at=now,
                )

            updated_case = self._fetch_case(conn, case_id)
            doc_row = conn.execute(
                "SELECT * FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            document = self._row_to_document(doc_row)
            result = DocumentRegistrationResult(
                case=updated_case,
                document=document,
                changed=True,
                invalidated_subtask_ids=tuple(invalidated_ids),
                previous_state=prev_state,
                idempotent_replay=False,
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=result.to_dict(),
                created_at=now,
            )
            return result

    def remove_document(
        self,
        *,
        case_id: str,
        doc_role: str,
        actor_id: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> DocumentRegistrationResult:
        """Deactivate the active document for ``doc_role`` and cascade-invalidate evidence."""
        operation = "remove_document"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "doc_role": doc_role,
                "actor_id": actor_id,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return DocumentRegistrationResult.from_dict(
                    cached, idempotent_replay=True
                )

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )
            if case.state in DOCUMENT_LOCKED_STATES:
                raise DocumentMutationNotAllowedError(case_id, case.state)

            active_row = conn.execute(
                """
                SELECT * FROM documents
                WHERE case_id = ? AND doc_role = ? AND is_active = 1
                """,
                (case_id, doc_role),
            ).fetchone()
            if active_row is None:
                raise PreconditionFailedError(
                    case_id, f"no active document found for doc_role '{doc_role}'"
                )

            now = _utc_now()
            prev_state = case.state
            removed_doc = self._row_to_document(active_row)

            conn.execute(
                "UPDATE documents SET is_active = 0 WHERE doc_id = ?",
                (removed_doc.doc_id,),
            )
            active_docs = self._fetch_active_documents(conn, case_id)
            new_bundle_hash = _compute_doc_bundle_hash(active_docs)
            new_epoch = case.epoch + 1
            new_doc_revision = case.doc_revision + 1

            subtask_rows = conn.execute(
                """
                SELECT subtask_id FROM subtasks
                WHERE case_id = ? AND (status IN (?, ?, ?) OR is_valid = 1)
                """,
                (
                    case_id,
                    SubTaskStatus.PENDING.value,
                    SubTaskStatus.RUNNING.value,
                    SubTaskStatus.COMPLETED.value,
                ),
            ).fetchall()
            invalidation_reason = (
                f"document_removed:{doc_role}:{removed_doc.sha256[:8]}"
            )
            invalidated_ids = [r["subtask_id"] for r in subtask_rows]
            for sid in invalidated_ids:
                conn.execute(
                    """
                    UPDATE subtasks
                    SET status = ?, is_valid = 0, invalidation_reason = ?, updated_at = ?
                    WHERE subtask_id = ?
                    """,
                    (
                        SubTaskStatus.INVALIDATED.value,
                        invalidation_reason,
                        now,
                        sid,
                    ),
                )

            new_state = case.state
            needs_reingest = 1 if case.needs_reingest else 0
            if case.state in ROLLBACK_TO_INGESTING_ON_DOC_CHANGE:
                new_state = CaseState.INGESTING
            elif case.state == CaseState.PAUSED:
                needs_reingest = 1

            conn.execute(
                """
                UPDATE cases
                SET state = ?,
                    epoch = ?,
                    doc_revision = ?,
                    doc_bundle_hash = ?,
                    needs_reingest = ?,
                    approved_by = NULL,
                    approved_at = NULL,
                    approval_comment = NULL,
                    rejection_reason = NULL,
                    updated_by = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (
                    new_state.value,
                    new_epoch,
                    new_doc_revision,
                    new_bundle_hash,
                    needs_reingest,
                    actor_id,
                    now,
                    case_id,
                ),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.DOCUMENT_REMOVED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=prev_state,
                to_state=new_state,
                detail={
                    "doc_id": removed_doc.doc_id,
                    "doc_role": doc_role,
                    "removed_sha256": removed_doc.sha256,
                    "doc_bundle_hash": new_bundle_hash,
                },
                created_at=now,
            )
            if invalidated_ids or new_state != prev_state or (
                prev_state == CaseState.PAUSED and needs_reingest == 1
            ):
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.DOCUMENT_CASCADE_INVALIDATED,
                    actor_id=actor_id,
                    epoch=new_epoch,
                    from_state=prev_state,
                    to_state=new_state,
                    detail={
                        "reason": invalidation_reason,
                        "invalidated_subtask_ids": invalidated_ids,
                        "needs_reingest": bool(needs_reingest),
                    },
                    created_at=now,
                )
            if new_state != prev_state:
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.STATE_TRANSITION,
                    actor_id=actor_id,
                    epoch=new_epoch,
                    from_state=prev_state,
                    to_state=new_state,
                    detail={"trigger": "document_removed_cascade_invalidation"},
                    created_at=now,
                )

            updated_case = self._fetch_case(conn, case_id)
            deactivated_doc = self._row_to_document(
                conn.execute(
                    "SELECT * FROM documents WHERE doc_id = ?", (removed_doc.doc_id,)
                ).fetchone()
            )
            outcome = DocumentRegistrationResult(
                case=updated_case,
                document=deactivated_doc,
                changed=True,
                invalidated_subtask_ids=tuple(invalidated_ids),
                previous_state=prev_state,
                idempotent_replay=False,
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    # ------------------------------------------------------------------
    # Forward Lifecycle Transitions
    # ------------------------------------------------------------------

    def start_ingesting(
        self,
        *,
        case_id: str,
        actor_id: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        operation = "start_ingesting"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.INGESTING
            if case.state != CaseState.DRAFT or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="start_ingesting requires case to be in DRAFT",
                )
            if not case.doc_bundle_hash:
                raise PreconditionFailedError(
                    case_id, "register at least one document before ingesting"
                )

            now = _utc_now()
            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"doc_bundle_hash": case.doc_bundle_hash},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            result = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=result.to_dict(),
                created_at=now,
            )
            return result

    def start_verifying(
        self,
        *,
        case_id: str,
        task_specs: Sequence[SubTaskSpec],
        actor_id: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> SubTaskBatchResult:
        operation = "start_verifying"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "task_specs": [s.to_dict() for s in task_specs],
                "actor_id": actor_id,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return SubTaskBatchResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.VERIFYING
            if case.state != CaseState.INGESTING or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="start_verifying requires case to be in INGESTING",
                )
            if not case.doc_bundle_hash:
                raise PreconditionFailedError(
                    case_id, "cannot enter VERIFYING without active documents"
                )

            now = _utc_now()
            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, needs_reingest = 0, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"task_count": len(task_specs)},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            subtasks = self._insert_subtasks(
                conn,
                case=updated_case,
                task_specs=task_specs,
                actor_id=actor_id,
                now=now,
            )
            result = SubTaskBatchResult(
                case=updated_case, subtasks=subtasks, idempotent_replay=False
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=result.to_dict(),
                created_at=now,
            )
            return result

    def dispatch_subtasks(
        self,
        *,
        case_id: str,
        task_specs: Sequence[SubTaskSpec],
        actor_id: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> SubTaskBatchResult:
        """Dispatch additional or replacement subtasks while in VERIFYING."""
        operation = "dispatch_subtasks"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "task_specs": [s.to_dict() for s in task_specs],
                "actor_id": actor_id,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return SubTaskBatchResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )
            if case.state != CaseState.VERIFYING:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    CaseState.VERIFYING,
                    reason="dispatch_subtasks requires case to be in VERIFYING",
                )
            now = _utc_now()
            subtasks = self._insert_subtasks(
                conn,
                case=case,
                task_specs=task_specs,
                actor_id=actor_id,
                now=now,
            )
            result = SubTaskBatchResult(
                case=case, subtasks=subtasks, idempotent_replay=False
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=result.to_dict(),
                created_at=now,
            )
            return result

    def start_subtask(
        self,
        *,
        case_id: str,
        subtask_id: str,
        expected_epoch: int,
        actor_id: str,
        idempotency_key: str | None = None,
    ) -> SubTaskMutationResult:
        """Mark a PENDING subtask as RUNNING, guarded by mandatory epoch fencing."""
        operation = "start_subtask"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "subtask_id": subtask_id,
                "expected_epoch": expected_epoch,
                "actor_id": actor_id,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return SubTaskMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            subtask = self._fetch_subtask(conn, case_id, subtask_id)

            if (
                case.epoch != expected_epoch
                or subtask.epoch != expected_epoch
                or subtask.status
                in {
                    SubTaskStatus.ABORTED_STALE,
                    SubTaskStatus.INVALIDATED,
                    SubTaskStatus.CANCEL_REQUESTED,
                    SubTaskStatus.CANCELED,
                }
            ):
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.STALE_WRITE_REJECTED,
                    actor_id=actor_id,
                    epoch=case.epoch,
                    from_state=case.state,
                    to_state=case.state,
                    detail={
                        "operation": operation,
                        "subtask_id": subtask_id,
                        "expected_epoch": expected_epoch,
                        "actual_case_epoch": case.epoch,
                        "subtask_epoch": subtask.epoch,
                        "subtask_status": subtask.status.value,
                    },
                )
                conn.execute("COMMIT")
                raise StaleEpochError(
                    case_id=case_id,
                    expected_epoch=expected_epoch,
                    actual_epoch=case.epoch,
                    subtask_id=subtask_id,
                    reason=f"subtask status={subtask.status.value}, case_state={case.state.value}",
                )

            if case.state != CaseState.VERIFYING:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    CaseState.VERIFYING,
                    reason="cannot start subtask outside VERIFYING state",
                )
            if subtask.status != SubTaskStatus.PENDING:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    case.state,
                    reason=f"subtask {subtask_id} is {subtask.status.value}, expected PENDING",
                )

            now = _utc_now()
            conn.execute(
                """
                UPDATE subtasks
                SET status = ?, updated_at = ?
                WHERE subtask_id = ?
                """,
                (SubTaskStatus.RUNNING.value, now, subtask_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.SUBTASK_STARTED,
                actor_id=actor_id,
                epoch=case.epoch,
                from_state=case.state,
                to_state=case.state,
                detail={"subtask_id": subtask_id, "task_type": subtask.task_type},
                created_at=now,
            )
            updated_subtask = self._fetch_subtask(conn, case_id, subtask_id)
            result = SubTaskMutationResult(
                case=case, subtask=updated_subtask, idempotent_replay=False
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=result.to_dict(),
                created_at=now,
            )
            return result

    def submit_subtask_result(
        self,
        *,
        case_id: str,
        subtask_id: str,
        expected_epoch: int,
        status: SubTaskStatus,
        result: dict[str, Any],
        actor_id: str,
        idempotency_key: str | None = None,
    ) -> SubTaskMutationResult:
        """Write back an async subtask outcome with mandatory epoch fencing."""
        if status not in {SubTaskStatus.COMPLETED, SubTaskStatus.FAILED}:
            raise ValueError(
                "submit_subtask_result only accepts SubTaskStatus.COMPLETED or FAILED"
            )

        operation = "submit_subtask_result"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "subtask_id": subtask_id,
                "expected_epoch": expected_epoch,
                "status": status.value,
                "result": result,
                "actor_id": actor_id,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return SubTaskMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            subtask = self._fetch_subtask(conn, case_id, subtask_id)

            is_stale = (
                case.epoch != expected_epoch
                or subtask.epoch != expected_epoch
                or subtask.doc_bundle_hash != case.doc_bundle_hash
                or subtask.status
                in {
                    SubTaskStatus.ABORTED_STALE,
                    SubTaskStatus.INVALIDATED,
                    SubTaskStatus.CANCEL_REQUESTED,
                    SubTaskStatus.CANCELED,
                }
            )
            if is_stale:
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.STALE_WRITE_REJECTED,
                    actor_id=actor_id,
                    epoch=case.epoch,
                    from_state=case.state,
                    to_state=case.state,
                    detail={
                        "operation": operation,
                        "subtask_id": subtask_id,
                        "expected_epoch": expected_epoch,
                        "actual_case_epoch": case.epoch,
                        "subtask_epoch": subtask.epoch,
                        "subtask_status": subtask.status.value,
                        "subtask_bundle_hash": subtask.doc_bundle_hash,
                        "case_bundle_hash": case.doc_bundle_hash,
                    },
                )
                conn.execute("COMMIT")
                raise StaleEpochError(
                    case_id=case_id,
                    expected_epoch=expected_epoch,
                    actual_epoch=case.epoch,
                    subtask_id=subtask_id,
                    reason=(
                        f"subtask_epoch={subtask.epoch}, "
                        f"subtask_status={subtask.status.value}, "
                        f"case_state={case.state.value}"
                    ),
                )

            if case.state != CaseState.VERIFYING:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    CaseState.VERIFYING,
                    reason="cannot submit subtask result outside VERIFYING state",
                )
            if subtask.status not in ACTIVE_SUBTASK_STATUSES:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    case.state,
                    reason=(
                        f"subtask {subtask_id} is already in terminal/non-active "
                        f"status {subtask.status.value}"
                    ),
                )

            now = _utc_now()
            is_valid = 1 if status == SubTaskStatus.COMPLETED else 0
            conn.execute(
                """
                UPDATE subtasks
                SET status = ?, is_valid = ?, result_json = ?, updated_at = ?
                WHERE subtask_id = ?
                """,
                (status.value, is_valid, _canonical_json(result), now, subtask_id),
            )
            event_type = (
                AuditEventType.SUBTASK_COMPLETED
                if status == SubTaskStatus.COMPLETED
                else AuditEventType.SUBTASK_FAILED
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=event_type,
                actor_id=actor_id,
                epoch=case.epoch,
                from_state=case.state,
                to_state=case.state,
                detail={
                    "subtask_id": subtask_id,
                    "task_type": subtask.task_type,
                    "status": status.value,
                },
                created_at=now,
            )
            updated_subtask = self._fetch_subtask(conn, case_id, subtask_id)
            outcome = SubTaskMutationResult(
                case=case, subtask=updated_subtask, idempotent_replay=False
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def complete_verification(
        self,
        *,
        case_id: str,
        actor_id: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        """Advance VERIFYING -> REVIEW_PENDING after proving all required evidence is fresh."""
        operation = "complete_verification"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.REVIEW_PENDING
            if case.state != CaseState.VERIFYING or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="complete_verification requires case to be in VERIFYING",
                )

            self._assert_verification_evidence_ready(conn, case)

            now = _utc_now()
            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"doc_bundle_hash": case.doc_bundle_hash},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def approve_case(
        self,
        *,
        case_id: str,
        actor_id: str,
        comment: str = "",
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        operation = "approve_case"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "comment": comment,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.APPROVED
            if case.state != CaseState.REVIEW_PENDING or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="approve_case requires case to be in REVIEW_PENDING",
                )

            # Defense-in-depth: verify fresh evidence matches current doc_bundle_hash.
            self._assert_verification_evidence_ready(conn, case)

            now = _utc_now()
            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?,
                    epoch = ?,
                    approved_by = ?,
                    approved_at = ?,
                    approval_comment = ?,
                    updated_by = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (
                    target.value,
                    new_epoch,
                    actor_id,
                    now,
                    comment,
                    actor_id,
                    now,
                    case_id,
                ),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CASE_APPROVED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={
                    "comment": comment,
                    "doc_bundle_hash": case.doc_bundle_hash,
                },
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "approve_case"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def reject_case(
        self,
        *,
        case_id: str,
        actor_id: str,
        reason: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        operation = "reject_case"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "reason": reason,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.REJECTED
            if case.state != CaseState.REVIEW_PENDING or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="reject_case requires case to be in REVIEW_PENDING",
                )

            now = _utc_now()
            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, rejection_reason = ?, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, reason, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CASE_REJECTED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"reason": reason},
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "reject_case"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def start_signing(
        self,
        *,
        case_id: str,
        actor_id: str,
        external_ref: str | None = None,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        operation = "start_signing"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "external_ref": external_ref,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.SIGNING
            if case.state != CaseState.APPROVED or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="start_signing requires case to be in APPROVED",
                )

            now = _utc_now()
            new_epoch = case.epoch + 1
            resolved_ref = external_ref or f"sign_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, signing_external_ref = ?, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, resolved_ref, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.SIGNING_STARTED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"signing_external_ref": resolved_ref},
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "start_signing"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def archive_case(
        self,
        *,
        case_id: str,
        actor_id: str,
        archive_ref: str | None = None,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        operation = "archive_case"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "archive_ref": archive_ref,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.ARCHIVED
            if case.state != CaseState.SIGNING or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="archive_case requires case to be in SIGNING",
                )

            now = _utc_now()
            new_epoch = case.epoch + 1
            resolved_ref = archive_ref or f"arch_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, archive_ref = ?, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, resolved_ref, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CASE_ARCHIVED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"archive_ref": resolved_ref},
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "archive_case"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    # ------------------------------------------------------------------
    # Reverse Control Flows: PAUSED and Two-Phase CANCELLING -> CANCELED
    # ------------------------------------------------------------------

    def pause_case(
        self,
        *,
        case_id: str,
        actor_id: str,
        reason: str = "",
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        """Pause an active case, bump epoch, and fence off in-flight subtasks."""
        operation = "pause_case"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "reason": reason,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.PAUSED
            if case.state not in PAUSABLE_STATES or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason=(
                        "pause_case is only allowed from "
                        f"{sorted(s.value for s in PAUSABLE_STATES)}"
                    ),
                )

            now = _utc_now()
            new_epoch = case.epoch + 1

            # Abort in-flight PENDING/RUNNING subtasks so they cannot write back later;
            # already COMPLETED subtasks for the same doc_bundle_hash remain valid.
            aborted_rows = conn.execute(
                """
                SELECT subtask_id FROM subtasks
                WHERE case_id = ? AND status IN (?, ?)
                """,
                (case_id, SubTaskStatus.PENDING.value, SubTaskStatus.RUNNING.value),
            ).fetchall()
            aborted_ids = [r["subtask_id"] for r in aborted_rows]
            if aborted_ids:
                conn.execute(
                    """
                    UPDATE subtasks
                    SET status = ?, is_valid = 0, invalidation_reason = ?, updated_at = ?
                    WHERE case_id = ? AND status IN (?, ?)
                    """,
                    (
                        SubTaskStatus.ABORTED_STALE.value,
                        f"paused:{reason}" if reason else "paused",
                        now,
                        case_id,
                        SubTaskStatus.PENDING.value,
                        SubTaskStatus.RUNNING.value,
                    ),
                )

            conn.execute(
                """
                UPDATE cases
                SET state = ?,
                    epoch = ?,
                    paused_from_state = ?,
                    updated_by = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, case.state.value, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CASE_PAUSED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={
                    "reason": reason,
                    "paused_from_state": case.state.value,
                    "aborted_subtask_ids": aborted_ids,
                },
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "pause_case"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def resume_case(
        self,
        *,
        case_id: str,
        actor_id: str,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        """Resume a PAUSED case, returning to INGESTING if documents changed while paused."""
        operation = "resume_case"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            if case.state != CaseState.PAUSED:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    None,
                    reason="resume_case requires case to be in PAUSED",
                )

            if case.needs_reingest or case.paused_from_state is None:
                target = CaseState.INGESTING
            else:
                target = case.paused_from_state

            if not is_transition_allowed(case.state, target):
                raise InvalidTransitionError(
                    case_id, case.state, target, reason="illegal resume target"
                )

            now = _utc_now()
            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?,
                    epoch = ?,
                    paused_from_state = NULL,
                    needs_reingest = 0,
                    updated_by = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CASE_RESUMED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={
                    "forced_reingest": case.needs_reingest,
                    "original_paused_from": (
                        case.paused_from_state.value
                        if case.paused_from_state
                        else None
                    ),
                },
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "resume_case"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def request_cancel(
        self,
        *,
        case_id: str,
        actor_id: str,
        reason: str = "",
        expected_epoch: int | None = None,
        auto_finalize_if_drained: bool = False,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        """Phase 1 of two-phase cancellation: move to CANCELLING and signal active subtasks."""
        operation = "request_cancel"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "reason": reason,
                "expected_epoch": expected_epoch,
                "auto_finalize_if_drained": auto_finalize_if_drained,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.CANCELLING
            if case.state not in CANCELLABLE_STATES or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason=f"cannot cancel case in state {case.state.value}",
                )

            now = _utc_now()
            new_epoch = case.epoch + 1

            active_rows = conn.execute(
                """
                SELECT subtask_id FROM subtasks
                WHERE case_id = ? AND status IN (?, ?)
                """,
                (case_id, SubTaskStatus.PENDING.value, SubTaskStatus.RUNNING.value),
            ).fetchall()
            signaled_ids = [r["subtask_id"] for r in active_rows]
            if signaled_ids:
                conn.execute(
                    """
                    UPDATE subtasks
                    SET status = ?, is_valid = 0, invalidation_reason = ?, updated_at = ?
                    WHERE case_id = ? AND status IN (?, ?)
                    """,
                    (
                        SubTaskStatus.CANCEL_REQUESTED.value,
                        f"cancel_requested:{reason}" if reason else "cancel_requested",
                        now,
                        case_id,
                        SubTaskStatus.PENDING.value,
                        SubTaskStatus.RUNNING.value,
                    ),
                )
                for sid in signaled_ids:
                    self._record_audit(
                        conn,
                        case_id=case_id,
                        event_type=AuditEventType.SUBTASK_CANCEL_REQUESTED,
                        actor_id=actor_id,
                        epoch=new_epoch,
                        from_state=case.state,
                        to_state=target,
                        detail={"subtask_id": sid, "reason": reason},
                        created_at=now,
                    )

            conn.execute(
                """
                UPDATE cases
                SET state = ?,
                    epoch = ?,
                    paused_from_state = NULL,
                    cancel_reason = ?,
                    updated_by = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, reason, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CANCEL_REQUESTED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={
                    "reason": reason,
                    "signaled_subtask_ids": signaled_ids,
                },
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "request_cancel"},
                created_at=now,
            )

            if auto_finalize_if_drained and not signaled_ids:
                final_epoch = new_epoch + 1
                conn.execute(
                    """
                    UPDATE cases
                    SET state = ?, epoch = ?, updated_by = ?, updated_at = ?
                    WHERE case_id = ?
                    """,
                    (CaseState.CANCELED.value, final_epoch, actor_id, now, case_id),
                )
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.CANCEL_FINALIZED,
                    actor_id=actor_id,
                    epoch=final_epoch,
                    from_state=CaseState.CANCELLING,
                    to_state=CaseState.CANCELED,
                    detail={"auto_finalized": True, "forced_subtask_ids": []},
                    created_at=now,
                )
                self._record_audit(
                    conn,
                    case_id=case_id,
                    event_type=AuditEventType.STATE_TRANSITION,
                    actor_id=actor_id,
                    epoch=final_epoch,
                    from_state=CaseState.CANCELLING,
                    to_state=CaseState.CANCELED,
                    detail={"trigger": "auto_finalize_cancel"},
                    created_at=now,
                )

            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def acknowledge_subtask_cancel(
        self,
        *,
        case_id: str,
        subtask_id: str,
        actor_id: str,
        note: str = "",
        idempotency_key: str | None = None,
    ) -> SubTaskMutationResult:
        """Worker/coordinator acknowledges a subtask has stopped during CANCELLING."""
        operation = "acknowledge_subtask_cancel"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "subtask_id": subtask_id,
                "actor_id": actor_id,
                "note": note,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return SubTaskMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            if case.state != CaseState.CANCELLING:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    CaseState.CANCELLING,
                    reason="acknowledge_subtask_cancel requires case to be in CANCELLING",
                )
            subtask = self._fetch_subtask(conn, case_id, subtask_id)
            if subtask.status != SubTaskStatus.CANCEL_REQUESTED:
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    case.state,
                    reason=(
                        f"subtask {subtask_id} is in status {subtask.status.value}, "
                        "expected CANCEL_REQUESTED"
                    ),
                )

            now = _utc_now()
            conn.execute(
                """
                UPDATE subtasks
                SET status = ?, is_valid = 0, updated_at = ?
                WHERE subtask_id = ?
                """,
                (SubTaskStatus.CANCELED.value, now, subtask_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.SUBTASK_CANCEL_ACKNOWLEDGED,
                actor_id=actor_id,
                epoch=case.epoch,
                from_state=case.state,
                to_state=case.state,
                detail={"subtask_id": subtask_id, "note": note},
                created_at=now,
            )
            updated_subtask = self._fetch_subtask(conn, case_id, subtask_id)
            outcome = SubTaskMutationResult(
                case=case, subtask=updated_subtask, idempotent_replay=False
            )
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome

    def finalize_cancel(
        self,
        *,
        case_id: str,
        actor_id: str,
        force: bool = False,
        expected_epoch: int | None = None,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        """Phase 2 of two-phase cancellation: CANCELLING -> CANCELED once drained or forced."""
        operation = "finalize_cancel"
        req_hash = _request_hash(
            operation,
            {
                "case_id": case_id,
                "actor_id": actor_id,
                "force": force,
                "expected_epoch": expected_epoch,
            },
        )
        with self._db.immediate_transaction() as conn:
            cached = self._check_idempotency(conn, idempotency_key, operation, req_hash)
            if cached is not None:
                return CaseMutationResult.from_dict(cached, idempotent_replay=True)

            case = self._fetch_case(conn, case_id)
            self._enforce_expected_epoch(
                conn,
                case,
                expected_epoch=expected_epoch,
                actor_id=actor_id,
                operation=operation,
            )

            target = CaseState.CANCELED
            if case.state != CaseState.CANCELLING or not is_transition_allowed(
                case.state, target
            ):
                raise InvalidTransitionError(
                    case_id,
                    case.state,
                    target,
                    reason="finalize_cancel requires case to be in CANCELLING",
                )

            blocking_rows = conn.execute(
                """
                SELECT subtask_id, status FROM subtasks
                WHERE case_id = ? AND status IN (?, ?, ?)
                """,
                (
                    case_id,
                    SubTaskStatus.PENDING.value,
                    SubTaskStatus.RUNNING.value,
                    SubTaskStatus.CANCEL_REQUESTED.value,
                ),
            ).fetchall()
            blocking_ids = [r["subtask_id"] for r in blocking_rows]

            if blocking_ids and not force:
                raise PreconditionFailedError(
                    case_id,
                    "subtasks have not acknowledged cancellation: "
                    f"{', '.join(blocking_ids)} (acknowledge them or pass force=True)",
                )

            now = _utc_now()
            forced_ids: list[str] = []
            if blocking_ids and force:
                forced_ids = blocking_ids
                conn.execute(
                    """
                    UPDATE subtasks
                    SET status = ?, is_valid = 0, invalidation_reason = ?, updated_at = ?
                    WHERE case_id = ? AND status IN (?, ?, ?)
                    """,
                    (
                        SubTaskStatus.CANCELED.value,
                        "force_canceled",
                        now,
                        case_id,
                        SubTaskStatus.PENDING.value,
                        SubTaskStatus.RUNNING.value,
                        SubTaskStatus.CANCEL_REQUESTED.value,
                    ),
                )

            new_epoch = case.epoch + 1
            conn.execute(
                """
                UPDATE cases
                SET state = ?, epoch = ?, updated_by = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (target.value, new_epoch, actor_id, now, case_id),
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.CANCEL_FINALIZED,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"force": force, "forced_subtask_ids": forced_ids},
                created_at=now,
            )
            self._record_audit(
                conn,
                case_id=case_id,
                event_type=AuditEventType.STATE_TRANSITION,
                actor_id=actor_id,
                epoch=new_epoch,
                from_state=case.state,
                to_state=target,
                detail={"trigger": "finalize_cancel"},
                created_at=now,
            )
            updated_case = self._fetch_case(conn, case_id)
            outcome = CaseMutationResult(case=updated_case, idempotent_replay=False)
            self._store_idempotency(
                conn,
                idempotency_key=idempotency_key,
                operation=operation,
                req_hash=req_hash,
                case_id=case_id,
                response_dict=outcome.to_dict(),
                created_at=now,
            )
            return outcome
