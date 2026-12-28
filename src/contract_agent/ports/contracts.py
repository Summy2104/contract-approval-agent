"""Port contracts (Protocols) and DTOs for external systems, Diff, and LLM."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ExternalContractRecord:
    """Metadata fetched from an external contract management system."""

    external_contract_id: str
    title: str
    counterparty: str
    contract_value: float
    currency: str
    documents: dict[str, str]  # doc_role -> doc_uri


@dataclass(frozen=True)
class ESignEnvelope:
    """External e-signature envelope receipt."""

    envelope_id: str
    case_id: str
    doc_bundle_hash: str
    signers: tuple[str, ...]
    status: str  # "SENT" | "SIGNED" | "CANCELED"
    idempotency_key: str


@dataclass(frozen=True)
class ArchiveReceipt:
    """External archive storage receipt."""

    archive_ref: str
    case_id: str
    doc_bundle_hash: str
    signed_ref: str
    idempotency_key: str


@dataclass(frozen=True)
class DiffComparisonResult:
    """Structured result from a document comparison engine."""

    job_id: str
    provider: str
    simulation: bool
    raw_sha256: str
    counts: dict[str, Any]
    hunks: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    artifacts: dict[str, str]
    business_verdict: str = "not_evaluated"

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "provider": self.provider,
            "simulation": self.simulation,
            "raw_sha256": self.raw_sha256,
            "counts": self.counts,
            "hunks": list(self.hunks),
            "warnings": list(self.warnings),
            "artifacts": self.artifacts,
            "business_verdict": self.business_verdict,
        }


@dataclass(frozen=True)
class TokenUsage:
    """Token accounting for LLM calls (used in v0.4 cost benchmarks)."""

    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass(frozen=True)
class IntentResult:
    """Structured intent parsed by the LLM from a natural-language user request."""

    intent: str  # "check_status" | "run_verification" | "pause_case" | "resume_case" | "request_cancel" | "approve_request" | "unknown"
    case_id: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    rationale: str = ""
    token_usage: TokenUsage = field(default_factory=TokenUsage)


@dataclass(frozen=True)
class ClauseFinding:
    """Single semantic risk finding with evidence pointers."""

    finding_id: str
    severity: str  # "high" | "medium" | "low" | "info"
    category: str
    summary: str
    hunk_id: str | None = None
    evidence_quote: str = ""
    recommendation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "severity": self.severity,
            "category": self.category,
            "summary": self.summary,
            "hunk_id": self.hunk_id,
            "evidence_quote": self.evidence_quote,
            "recommendation": self.recommendation,
        }


@dataclass(frozen=True)
class SemanticReviewResult:
    """Structured LLM semantic clause review output (advisory only)."""

    risk_level: str  # "high" | "medium" | "low"
    findings: tuple[ClauseFinding, ...]
    prompt_injection_detected: bool = False
    model_name: str = "deterministic-mock-llm"
    token_usage: TokenUsage = field(default_factory=TokenUsage)
    advisory_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk_level": self.risk_level,
            "findings": [f.to_dict() for f in self.findings],
            "prompt_injection_detected": self.prompt_injection_detected,
            "model_name": self.model_name,
            "token_usage": self.token_usage.to_dict(),
            "advisory_only": self.advisory_only,
        }


@dataclass(frozen=True)
class ApprovalSummary:
    """Evidence-cited summary prepared for human approvers (never auto-approves)."""

    headline: str
    risk_level: str
    key_changes: tuple[str, ...]
    risk_highlights: tuple[str, ...]
    citations: tuple[dict[str, Any], ...]
    recommendation: str
    advisory_only: bool = True
    token_usage: TokenUsage = field(default_factory=TokenUsage)

    def to_dict(self) -> dict[str, Any]:
        return {
            "headline": self.headline,
            "risk_level": self.risk_level,
            "key_changes": list(self.key_changes),
            "risk_highlights": list(self.risk_highlights),
            "citations": list(self.citations),
            "recommendation": self.recommendation,
            "advisory_only": self.advisory_only,
            "token_usage": self.token_usage.to_dict(),
        }


@runtime_checkable
class ContractSystemPort(Protocol):
    """Port for integrating with an upstream Contract Lifecycle Management (CLM) system."""

    def get_contract_record(self, external_contract_id: str) -> ExternalContractRecord: ...

    def fetch_document_bytes(self, doc_uri: str) -> bytes: ...

    def sync_case_status(
        self, case_id: str, state: str, summary: dict[str, Any]
    ) -> None: ...


@runtime_checkable
class ESignPort(Protocol):
    """Port for integrating with an external e-signature service."""

    def create_envelope(
        self,
        *,
        case_id: str,
        doc_bundle_hash: str,
        signers: tuple[str, ...],
        idempotency_key: str,
    ) -> ESignEnvelope: ...

    def cancel_envelope(
        self,
        *,
        envelope_id: str,
        reason: str,
        idempotency_key: str,
    ) -> ESignEnvelope: ...

    def get_envelope_status(self, envelope_id: str) -> ESignEnvelope: ...


@runtime_checkable
class ArchivePort(Protocol):
    """Port for archiving signed contract bundles and audit trails."""

    def archive_bundle(
        self,
        *,
        case_id: str,
        doc_bundle_hash: str,
        signed_ref: str,
        audit_summary: dict[str, Any],
        idempotency_key: str,
    ) -> ArchiveReceipt: ...


@runtime_checkable
class DiffEnginePort(Protocol):
    """Port for document comparison and structured hunk generation."""

    def compare_documents(
        self,
        left_path: str | Path,
        right_path: str | Path,
    ) -> DiffComparisonResult: ...

    def read_hunk_context(
        self,
        job_id: str,
        hunk_id: str,
        *,
        side: str = "left",
        scope: str = "paragraph",
        offset: int = 0,
        limit: int = 4000,
    ) -> dict[str, Any]: ...


@runtime_checkable
class LLMProviderPort(Protocol):
    """Restricted LLM port: intent understanding, semantic clause analysis, and summaries."""

    def classify_intent(
        self, user_message: str, context: dict[str, Any] | None = None
    ) -> IntentResult: ...

    def analyze_clauses(
        self,
        *,
        diff_hunks: tuple[dict[str, Any], ...],
        contract_text: str,
        rule_findings: tuple[dict[str, Any], ...],
    ) -> SemanticReviewResult: ...

    def summarize_for_approval(
        self,
        *,
        case_id: str,
        title: str,
        doc_bundle_hash: str,
        diff_result: DiffComparisonResult | None,
        semantic_review: SemanticReviewResult,
        rule_findings: tuple[dict[str, Any], ...],
    ) -> ApprovalSummary: ...
