"""Data models for the Code-First hybrid orchestrator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from contract_agent.domain.models import ContractCase
from contract_agent.ports.contracts import (
    ApprovalSummary,
    DiffComparisonResult,
    IntentResult,
    SemanticReviewResult,
)


@dataclass(frozen=True)
class DocumentInput:
    """Document payload passed into the orchestrator for registration and verification."""

    doc_role: str
    filename: str
    content: bytes


@dataclass(frozen=True)
class RuleCheckFinding:
    """Deterministic code-based rule check finding (zero LLM involvement)."""

    rule_id: str
    severity: str  # "high" | "medium" | "low" | "info"
    message: str
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "message": self.message,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class VerificationRunResult:
    """Complete output of a Code-First parallel verification run."""

    case: ContractCase
    diff_result: DiffComparisonResult | None
    rule_findings: tuple[RuleCheckFinding, ...]
    semantic_review: SemanticReviewResult
    approval_summary: ApprovalSummary
    elapsed_ms: float
    llm_calls: int
    total_tokens: int
    reused_subtasks: tuple[str, ...] = ()
    chunk_plans: dict[str, dict[str, Any]] = field(default_factory=dict)
    checkpoints_reused: int = 0
    cross_doc_result: dict[str, Any] | None = None
    ocr_reports: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case.to_dict(),
            "diff_result": self.diff_result.to_dict() if self.diff_result else None,
            "rule_findings": [r.to_dict() for r in self.rule_findings],
            "semantic_review": self.semantic_review.to_dict(),
            "approval_summary": self.approval_summary.to_dict(),
            "elapsed_ms": round(self.elapsed_ms, 2),
            "llm_calls": self.llm_calls,
            "total_tokens": self.total_tokens,
            "reused_subtasks": list(self.reused_subtasks),
            "chunk_plans": self.chunk_plans,
            "checkpoints_reused": self.checkpoints_reused,
            "cross_doc_result": self.cross_doc_result,
            "ocr_reports": self.ocr_reports,
        }


@dataclass(frozen=True)
class IntentDispatchResult:
    """Outcome of routing a natural-language user message through Code-First orchestration."""

    intent: IntentResult
    action_taken: str
    requires_explicit_approval: bool
    payload: dict[str, Any]
