"""Multi-contract isolated contexts and SQLite-backed task-level Checkpoints (v0.3).

Checkpoints are keyed by ``(case_id, doc_role, doc_sha256, chunk_id, stage)`` so:
1. Multiple contracts/supplements in the same case never bleed context into each other.
2. Pausing or crashing mid-way through a 30-clause document resumes from the next
   unfinished chunk instead of redoing completed chunks.
3. Updating a document's bytes changes ``doc_sha256``, automatically invalidating stale
   checkpoints for that document while keeping unchanged sibling documents' checkpoints intact.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from contract_agent.state_machine.db import SQLiteDatabase

_CHECKPOINT_DDL = """
CREATE TABLE IF NOT EXISTS task_checkpoints (
    case_id TEXT NOT NULL,
    doc_role TEXT NOT NULL,
    doc_sha256 TEXT NOT NULL CHECK (length(doc_sha256) = 64),
    chunk_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK (epoch >= 1),
    status TEXT NOT NULL,
    output_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (case_id, doc_role, doc_sha256, chunk_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_task_checkpoints_lookup
    ON task_checkpoints(case_id, doc_role, doc_sha256, stage);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class CheckpointRecord:
    """Single persisted chunk/stage checkpoint."""

    case_id: str
    doc_role: str
    doc_sha256: str
    chunk_id: str
    stage: str
    epoch: int
    status: str
    output: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class IsolatedDocumentContext:
    """Strictly isolated review context for a single document role in a multi-doc case."""

    case_id: str
    doc_role: str
    filename: str
    doc_sha256: str
    extracted_text: str
    used_ocr: bool
    ocr_confidence: float | None
    warnings: tuple[str, ...] = ()


class TaskCheckpointStore:
    """ACID SQLite (WAL) store for chunk-level task checkpoints."""

    def __init__(self, db: SQLiteDatabase) -> None:
        self._db = db
        self._initialize_table()

    def _initialize_table(self) -> None:
        with self._db.immediate_transaction() as conn:
            for stmt in _CHECKPOINT_DDL.strip().split(";"):
                sql = stmt.strip()
                if sql:
                    conn.execute(sql)

    def save_checkpoint(
        self,
        *,
        case_id: str,
        doc_role: str,
        doc_sha256: str,
        chunk_id: str,
        stage: str,
        epoch: int,
        output: dict[str, Any],
        status: str = "COMPLETED",
    ) -> CheckpointRecord:
        now = _utc_now()
        payload_json = json.dumps(
            output, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        with self._db.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT INTO task_checkpoints (
                    case_id, doc_role, doc_sha256, chunk_id, stage,
                    epoch, status, output_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_id, doc_role, doc_sha256, chunk_id, stage)
                DO UPDATE SET
                    epoch = excluded.epoch,
                    status = excluded.status,
                    output_json = excluded.output_json,
                    updated_at = excluded.updated_at
                """,
                (
                    case_id,
                    doc_role,
                    doc_sha256,
                    chunk_id,
                    stage,
                    epoch,
                    status,
                    payload_json,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM task_checkpoints
                WHERE case_id = ? AND doc_role = ? AND doc_sha256 = ?
                  AND chunk_id = ? AND stage = ?
                """,
                (case_id, doc_role, doc_sha256, chunk_id, stage),
            ).fetchone()
        return CheckpointRecord(
            case_id=row["case_id"],
            doc_role=row["doc_role"],
            doc_sha256=row["doc_sha256"],
            chunk_id=row["chunk_id"],
            stage=row["stage"],
            epoch=int(row["epoch"]),
            status=row["status"],
            output=json.loads(row["output_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def load_checkpoints(
        self,
        *,
        case_id: str,
        doc_role: str,
        doc_sha256: str,
        stage: str,
    ) -> dict[str, CheckpointRecord]:
        """Load all completed checkpoints strictly matching this document's SHA-256."""
        with self._db.read_snapshot() as conn:
            rows = conn.execute(
                """
                SELECT * FROM task_checkpoints
                WHERE case_id = ? AND doc_role = ? AND doc_sha256 = ?
                  AND stage = ? AND status = 'COMPLETED'
                ORDER BY chunk_id ASC
                """,
                (case_id, doc_role, doc_sha256, stage),
            ).fetchall()
        return {
            row["chunk_id"]: CheckpointRecord(
                case_id=row["case_id"],
                doc_role=row["doc_role"],
                doc_sha256=row["doc_sha256"],
                chunk_id=row["chunk_id"],
                stage=row["stage"],
                epoch=int(row["epoch"]),
                status=row["status"],
                output=json.loads(row["output_json"]),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        }

    def purge_stale_for_role(
        self,
        *,
        case_id: str,
        doc_role: str,
        keep_sha256: str,
    ) -> int:
        """Delete outdated checkpoints for a document role after its content changed."""
        with self._db.immediate_transaction() as conn:
            cursor = conn.execute(
                """
                DELETE FROM task_checkpoints
                WHERE case_id = ? AND doc_role = ? AND doc_sha256 != ?
                """,
                (case_id, doc_role, keep_sha256),
            )
            return int(cursor.rowcount)
