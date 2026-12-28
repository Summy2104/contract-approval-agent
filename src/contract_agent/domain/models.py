"""Immutable domain data models and typed operation results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from contract_agent.domain.states import AuditEventType, CaseState, SubTaskStatus


@dataclass(frozen=True)
class ContractCase:
    """Snapshot of a contract approval case."""

    case_id: str
    title: str
    state: CaseState
    epoch: int
    doc_revision: int
    doc_bundle_hash: str | None
    paused_from_state: CaseState | None
    needs_reingest: bool
    cancel_reason: str | None
    approved_by: str | None
    approved_at: str | None
    approval_comment: str | None
    rejection_reason: str | None
    signing_external_ref: str | None
    archive_ref: str | None
    metadata: dict[str, Any]
    created_by: str
    updated_by: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "state": self.state.value,
            "epoch": self.epoch,
            "doc_revision": self.doc_revision,
            "doc_bundle_hash": self.doc_bundle_hash,
            "paused_from_state": (
                self.paused_from_state.value if self.paused_from_state else None
            ),
            "needs_reingest": self.needs_reingest,
            "cancel_reason": self.cancel_reason,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "approval_comment": self.approval_comment,
            "rejection_reason": self.rejection_reason,
            "signing_external_ref": self.signing_external_ref,
            "archive_ref": self.archive_ref,
            "metadata": self.metadata,
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContractCase:
        paused_from = data.get("paused_from_state")
        return cls(
            case_id=data["case_id"],
            title=data["title"],
            state=CaseState(data["state"]),
            epoch=int(data["epoch"]),
            doc_revision=int(data["doc_revision"]),
            doc_bundle_hash=data.get("doc_bundle_hash"),
            paused_from_state=CaseState(paused_from) if paused_from else None,
            needs_reingest=bool(data["needs_reingest"]),
            cancel_reason=data.get("cancel_reason"),
            approved_by=data.get("approved_by"),
            approved_at=data.get("approved_at"),
            approval_comment=data.get("approval_comment"),
            rejection_reason=data.get("rejection_reason"),
            signing_external_ref=data.get("signing_external_ref"),
            archive_ref=data.get("archive_ref"),
            metadata=dict(data.get("metadata") or {}),
            created_by=data["created_by"],
            updated_by=data["updated_by"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
        )


@dataclass(frozen=True)
class DocumentRecord:
    """Versioned contract document metadata and SHA-256 fingerprint."""

    doc_id: str
    case_id: str
    doc_role: str
    filename: str
    sha256: str
    byte_size: int
    version: int
    is_active: bool
    registered_by: str
    registered_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "case_id": self.case_id,
            "doc_role": self.doc_role,
            "filename": self.filename,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
            "version": self.version,
            "is_active": self.is_active,
            "registered_by": self.registered_by,
            "registered_at": self.registered_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DocumentRecord:
        return cls(
            doc_id=data["doc_id"],
            case_id=data["case_id"],
            doc_role=data["doc_role"],
            filename=data["filename"],
            sha256=data["sha256"],
            byte_size=int(data["byte_size"]),
            version=int(data["version"]),
            is_active=bool(data["is_active"]),
            registered_by=data["registered_by"],
            registered_at=data["registered_at"],
        )


@dataclass(frozen=True)
class SubTaskSpec:
    """Specification for creating a verification subtask."""

    task_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_type": self.task_type,
            "payload": self.payload,
            "required": self.required,
        }


@dataclass(frozen=True)
class SubTaskRecord:
    """Tracked async verification subtask bound to an epoch and document bundle hash."""

    subtask_id: str
    case_id: str
    task_type: str
    status: SubTaskStatus
    epoch: int
    doc_bundle_hash: str
    required: bool
    is_valid: bool
    payload: dict[str, Any]
    result: dict[str, Any] | None
    invalidation_reason: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtask_id": self.subtask_id,
            "case_id": self.case_id,
            "task_type": self.task_type,
            "status": self.status.value,
            "epoch": self.epoch,
            "doc_bundle_hash": self.doc_bundle_hash,
            "required": self.required,
            "is_valid": self.is_valid,
            "payload": self.payload,
            "result": self.result,
            "invalidation_reason": self.invalidation_reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SubTaskRecord:
        return cls(
            subtask_id=data["subtask_id"],
            case_id=data["case_id"],
            task_type=data["task_type"],
            status=SubTaskStatus(data["status"]),
            epoch=int(data["epoch"]),
            doc_bundle_hash=data["doc_bundle_hash"],
            required=bool(data["required"]),
            is_valid=bool(data["is_valid"]),
            payload=dict(data.get("payload") or {}),
            result=dict(data["result"]) if data.get("result") is not None else None,
            invalidation_reason=data.get("invalidation_reason"),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
        )


@dataclass(frozen=True)
class AuditEvent:
    """Immutable audit log entry."""

    event_id: int
    case_id: str
    event_type: AuditEventType
    actor_id: str
    epoch: int
    from_state: CaseState | None
    to_state: CaseState | None
    detail: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class CaseMutationResult:
    """Standard return object for case-level state mutations."""

    case: ContractCase
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"case": self.case.to_dict()}

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], *, idempotent_replay: bool
    ) -> CaseMutationResult:
        return cls(
            case=ContractCase.from_dict(data["case"]),
            idempotent_replay=idempotent_replay,
        )


@dataclass(frozen=True)
class DocumentRegistrationResult:
    """Result of registering or updating a contract document."""

    case: ContractCase
    document: DocumentRecord
    changed: bool
    invalidated_subtask_ids: tuple[str, ...]
    previous_state: CaseState
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case.to_dict(),
            "document": self.document.to_dict(),
            "changed": self.changed,
            "invalidated_subtask_ids": list(self.invalidated_subtask_ids),
            "previous_state": self.previous_state.value,
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], *, idempotent_replay: bool
    ) -> DocumentRegistrationResult:
        return cls(
            case=ContractCase.from_dict(data["case"]),
            document=DocumentRecord.from_dict(data["document"]),
            changed=bool(data["changed"]),
            invalidated_subtask_ids=tuple(data["invalidated_subtask_ids"]),
            previous_state=CaseState(data["previous_state"]),
            idempotent_replay=idempotent_replay,
        )


@dataclass(frozen=True)
class SubTaskBatchResult:
    """Result of starting verification or dispatching a batch of subtasks."""

    case: ContractCase
    subtasks: tuple[SubTaskRecord, ...]
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case.to_dict(),
            "subtasks": [s.to_dict() for s in self.subtasks],
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], *, idempotent_replay: bool
    ) -> SubTaskBatchResult:
        return cls(
            case=ContractCase.from_dict(data["case"]),
            subtasks=tuple(SubTaskRecord.from_dict(s) for s in data["subtasks"]),
            idempotent_replay=idempotent_replay,
        )


@dataclass(frozen=True)
class SubTaskMutationResult:
    """Result of mutating a single subtask (start, submit result, cancel ack)."""

    case: ContractCase
    subtask: SubTaskRecord
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case.to_dict(),
            "subtask": self.subtask.to_dict(),
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], *, idempotent_replay: bool
    ) -> SubTaskMutationResult:
        return cls(
            case=ContractCase.from_dict(data["case"]),
            subtask=SubTaskRecord.from_dict(data["subtask"]),
            idempotent_replay=idempotent_replay,
        )
