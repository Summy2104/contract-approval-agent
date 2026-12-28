"""Domain states, transition rules, and lifecycle constants."""

from __future__ import annotations

from enum import Enum


class CaseState(str, Enum):
    """Contract approval case lifecycle states (forward + reverse control)."""

    DRAFT = "DRAFT"
    INGESTING = "INGESTING"
    VERIFYING = "VERIFYING"
    REVIEW_PENDING = "REVIEW_PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SIGNING = "SIGNING"
    ARCHIVED = "ARCHIVED"
    PAUSED = "PAUSED"
    CANCELLING = "CANCELLING"
    CANCELED = "CANCELED"


class SubTaskStatus(str, Enum):
    """Execution and validity status of an async verification subtask."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELED = "CANCELED"
    ABORTED_STALE = "ABORTED_STALE"
    INVALIDATED = "INVALIDATED"


class AuditEventType(str, Enum):
    """Append-only audit event taxonomy."""

    CASE_CREATED = "CASE_CREATED"
    DOCUMENT_REGISTERED = "DOCUMENT_REGISTERED"
    DOCUMENT_UNCHANGED = "DOCUMENT_UNCHANGED"
    DOCUMENT_REMOVED = "DOCUMENT_REMOVED"
    DOCUMENT_CASCADE_INVALIDATED = "DOCUMENT_CASCADE_INVALIDATED"
    STATE_TRANSITION = "STATE_TRANSITION"
    SUBTASK_CREATED = "SUBTASK_CREATED"
    SUBTASK_STARTED = "SUBTASK_STARTED"
    SUBTASK_COMPLETED = "SUBTASK_COMPLETED"
    SUBTASK_FAILED = "SUBTASK_FAILED"
    SUBTASK_CANCEL_REQUESTED = "SUBTASK_CANCEL_REQUESTED"
    SUBTASK_CANCEL_ACKNOWLEDGED = "SUBTASK_CANCEL_ACKNOWLEDGED"
    SUBTASK_INVALIDATED = "SUBTASK_INVALIDATED"
    STALE_WRITE_REJECTED = "STALE_WRITE_REJECTED"
    CASE_PAUSED = "CASE_PAUSED"
    CASE_RESUMED = "CASE_RESUMED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCEL_FINALIZED = "CANCEL_FINALIZED"
    CASE_APPROVED = "CASE_APPROVED"
    CASE_REJECTED = "CASE_REJECTED"
    SIGNING_STARTED = "SIGNING_STARTED"
    CASE_ARCHIVED = "CASE_ARCHIVED"


TERMINAL_STATES: frozenset[CaseState] = frozenset(
    {CaseState.ARCHIVED, CaseState.CANCELED}
)

DOCUMENT_LOCKED_STATES: frozenset[CaseState] = frozenset(
    {
        CaseState.SIGNING,
        CaseState.ARCHIVED,
        CaseState.CANCELLING,
        CaseState.CANCELED,
    }
)

PAUSABLE_STATES: frozenset[CaseState] = frozenset(
    {
        CaseState.INGESTING,
        CaseState.VERIFYING,
        CaseState.REVIEW_PENDING,
    }
)

CANCELLABLE_STATES: frozenset[CaseState] = frozenset(
    {
        CaseState.DRAFT,
        CaseState.INGESTING,
        CaseState.VERIFYING,
        CaseState.REVIEW_PENDING,
        CaseState.PAUSED,
        CaseState.APPROVED,
        CaseState.REJECTED,
        CaseState.SIGNING,
    }
)

ROLLBACK_TO_INGESTING_ON_DOC_CHANGE: frozenset[CaseState] = frozenset(
    {
        CaseState.VERIFYING,
        CaseState.REVIEW_PENDING,
        CaseState.APPROVED,
        CaseState.REJECTED,
    }
)

ACTIVE_SUBTASK_STATUSES: frozenset[SubTaskStatus] = frozenset(
    {SubTaskStatus.PENDING, SubTaskStatus.RUNNING}
)

DRAIN_BLOCKING_SUBTASK_STATUSES: frozenset[SubTaskStatus] = frozenset(
    {
        SubTaskStatus.PENDING,
        SubTaskStatus.RUNNING,
        SubTaskStatus.CANCEL_REQUESTED,
    }
)

ALLOWED_TRANSITIONS: dict[CaseState, frozenset[CaseState]] = {
    CaseState.DRAFT: frozenset({CaseState.INGESTING, CaseState.CANCELLING}),
    CaseState.INGESTING: frozenset(
        {CaseState.VERIFYING, CaseState.PAUSED, CaseState.CANCELLING}
    ),
    CaseState.VERIFYING: frozenset(
        {
            CaseState.REVIEW_PENDING,
            CaseState.INGESTING,
            CaseState.PAUSED,
            CaseState.CANCELLING,
        }
    ),
    CaseState.REVIEW_PENDING: frozenset(
        {
            CaseState.APPROVED,
            CaseState.REJECTED,
            CaseState.INGESTING,
            CaseState.PAUSED,
            CaseState.CANCELLING,
        }
    ),
    CaseState.APPROVED: frozenset(
        {CaseState.SIGNING, CaseState.INGESTING, CaseState.CANCELLING}
    ),
    CaseState.REJECTED: frozenset({CaseState.INGESTING, CaseState.CANCELLING}),
    CaseState.SIGNING: frozenset({CaseState.ARCHIVED, CaseState.CANCELLING}),
    CaseState.ARCHIVED: frozenset(),
    CaseState.PAUSED: frozenset(
        {
            CaseState.INGESTING,
            CaseState.VERIFYING,
            CaseState.REVIEW_PENDING,
            CaseState.CANCELLING,
        }
    ),
    CaseState.CANCELLING: frozenset({CaseState.CANCELED}),
    CaseState.CANCELED: frozenset(),
}


def is_transition_allowed(from_state: CaseState, to_state: CaseState) -> bool:
    """Return True if transitioning from ``from_state`` to ``to_state`` is legal."""
    return to_state in ALLOWED_TRANSITIONS[from_state]
