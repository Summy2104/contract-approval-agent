"""Domain exception hierarchy for the contract approval state machine."""

from __future__ import annotations

from contract_agent.domain.states import CaseState


class ContractAgentError(Exception):
    """Base exception for all contract-approval-agent domain errors."""


class CaseNotFoundError(ContractAgentError):
    """Raised when a target case_id does not exist."""

    def __init__(self, case_id: str) -> None:
        self.case_id = case_id
        super().__init__(f"Case not found: {case_id}")


class SubTaskNotFoundError(ContractAgentError):
    """Raised when a target subtask_id does not exist for a case."""

    def __init__(self, case_id: str, subtask_id: str) -> None:
        self.case_id = case_id
        self.subtask_id = subtask_id
        super().__init__(f"Subtask not found: {subtask_id} (case={case_id})")


class InvalidTransitionError(ContractAgentError):
    """Raised when a state transition violates the state machine transition matrix."""

    def __init__(
        self,
        case_id: str,
        from_state: CaseState,
        to_state: CaseState | None = None,
        reason: str = "",
    ) -> None:
        self.case_id = case_id
        self.from_state = from_state
        self.to_state = to_state
        self.reason = reason
        target_str = to_state.value if to_state is not None else "N/A"
        detail = f" ({reason})" if reason else ""
        super().__init__(
            f"Invalid state transition for case {case_id}: "
            f"{from_state.value} -> {target_str}{detail}"
        )


class DocumentMutationNotAllowedError(InvalidTransitionError):
    """Raised when attempting to register/replace documents in a locked case state."""

    def __init__(self, case_id: str, current_state: CaseState) -> None:
        super().__init__(
            case_id=case_id,
            from_state=current_state,
            to_state=None,
            reason=f"documents are locked in state {current_state.value}",
        )


class StaleEpochError(ContractAgentError):
    """Raised when an operation or async subtask write-back uses an outdated epoch."""

    def __init__(
        self,
        case_id: str,
        expected_epoch: int,
        actual_epoch: int,
        subtask_id: str | None = None,
        reason: str = "",
    ) -> None:
        self.case_id = case_id
        self.expected_epoch = expected_epoch
        self.actual_epoch = actual_epoch
        self.subtask_id = subtask_id
        self.reason = reason
        subtask_part = f", subtask={subtask_id}" if subtask_id else ""
        detail = f" ({reason})" if reason else ""
        super().__init__(
            f"Stale epoch rejected for case {case_id}{subtask_part}: "
            f"expected={expected_epoch}, actual={actual_epoch}{detail}"
        )


class PreconditionFailedError(ContractAgentError):
    """Raised when domain invariants required for a transition are not satisfied."""

    def __init__(self, case_id: str, reason: str) -> None:
        self.case_id = case_id
        self.reason = reason
        super().__init__(f"Precondition failed for case {case_id}: {reason}")


class IdempotencyConflictError(ContractAgentError):
    """Raised when an idempotency key is reused with a different operation or payload."""

    def __init__(
        self,
        idempotency_key: str,
        existing_operation: str,
        attempted_operation: str,
    ) -> None:
        self.idempotency_key = idempotency_key
        self.existing_operation = existing_operation
        self.attempted_operation = attempted_operation
        super().__init__(
            f"Idempotency key conflict for '{idempotency_key}': "
            f"existing_op={existing_operation}, attempted_op={attempted_operation}"
        )
