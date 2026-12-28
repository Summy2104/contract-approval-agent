"""Pluggable Mock Adapters for Contract System, E-Sign, Archive, and LLM."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
import uuid
from typing import Any

from contract_agent.ports.contracts import (
    ApprovalSummary,
    ArchiveReceipt,
    ClauseFinding,
    DiffComparisonResult,
    ESignEnvelope,
    ExternalContractRecord,
    IntentResult,
    SemanticReviewResult,
    TokenUsage,
)


class ExternalAdapterError(RuntimeError):
    """Raised when an external system adapter fails or rejects a request."""


class MockContractSystemAdapter:
    """Thread-safe in-memory mock CLM system with status sync log."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._contracts: dict[str, ExternalContractRecord] = {}
        self._blobs: dict[str, bytes] = {}
        self.status_sync_log: list[dict[str, Any]] = []

    def seed_contract(
        self,
        record: ExternalContractRecord,
        document_blobs: dict[str, bytes],
    ) -> None:
        with self._lock:
            self._contracts[record.external_contract_id] = record
            self._blobs.update(document_blobs)

    def get_contract_record(self, external_contract_id: str) -> ExternalContractRecord:
        with self._lock:
            if external_contract_id not in self._contracts:
                raise KeyError(f"Unknown external contract: {external_contract_id}")
            return self._contracts[external_contract_id]

    def fetch_document_bytes(self, doc_uri: str) -> bytes:
        with self._lock:
            if doc_uri not in self._blobs:
                raise KeyError(f"Unknown document URI: {doc_uri}")
            return self._blobs[doc_uri]

    def sync_case_status(
        self, case_id: str, state: str, summary: dict[str, Any]
    ) -> None:
        with self._lock:
            self.status_sync_log.append(
                {"case_id": case_id, "state": state, "summary": summary}
            )


class MockESignAdapter:
    """Thread-safe idempotent mock e-signature provider with optional fault injection."""

    def __init__(self, *, fail_next_create: bool = False) -> None:
        self._lock = threading.Lock()
        self._envelopes: dict[str, ESignEnvelope] = {}
        self._by_idempotency: dict[str, ESignEnvelope] = {}
        self.fail_next_create = fail_next_create
        self.create_call_count = 0
        self.cancel_call_count = 0

    def create_envelope(
        self,
        *,
        case_id: str,
        doc_bundle_hash: str,
        signers: tuple[str, ...],
        idempotency_key: str,
    ) -> ESignEnvelope:
        if not idempotency_key:
            raise ValueError("ESignPort.create_envelope requires a non-empty idempotency_key")
        with self._lock:
            if idempotency_key in self._by_idempotency:
                return self._by_idempotency[idempotency_key]
            if self.fail_next_create:
                self.fail_next_create = False
                raise ExternalAdapterError("Simulated transient e-sign API failure")
            self.create_call_count += 1
            envelope_id = f"env_{uuid.uuid4().hex[:12]}"
            envelope = ESignEnvelope(
                envelope_id=envelope_id,
                case_id=case_id,
                doc_bundle_hash=doc_bundle_hash,
                signers=tuple(signers),
                status="SENT",
                idempotency_key=idempotency_key,
            )
            self._envelopes[envelope_id] = envelope
            self._by_idempotency[idempotency_key] = envelope
            return envelope

    def cancel_envelope(
        self,
        *,
        envelope_id: str,
        reason: str,
        idempotency_key: str,
    ) -> ESignEnvelope:
        del reason  # Audited in state machine
        with self._lock:
            if idempotency_key in self._by_idempotency:
                return self._by_idempotency[idempotency_key]
            if envelope_id not in self._envelopes:
                raise KeyError(f"Unknown e-sign envelope: {envelope_id}")
            self.cancel_call_count += 1
            existing = self._envelopes[envelope_id]
            canceled = ESignEnvelope(
                envelope_id=existing.envelope_id,
                case_id=existing.case_id,
                doc_bundle_hash=existing.doc_bundle_hash,
                signers=existing.signers,
                status="CANCELED",
                idempotency_key=idempotency_key,
            )
            self._envelopes[envelope_id] = canceled
            self._by_idempotency[idempotency_key] = canceled
            return canceled

    def get_envelope_status(self, envelope_id: str) -> ESignEnvelope:
        with self._lock:
            if envelope_id not in self._envelopes:
                raise KeyError(f"Unknown e-sign envelope: {envelope_id}")
            return self._envelopes[envelope_id]


class MockArchiveAdapter:
    """Thread-safe idempotent mock archive provider."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._receipts: dict[str, ArchiveReceipt] = {}
        self._by_idempotency: dict[str, ArchiveReceipt] = {}
        self.archive_call_count = 0

    def archive_bundle(
        self,
        *,
        case_id: str,
        doc_bundle_hash: str,
        signed_ref: str,
        audit_summary: dict[str, Any],
        idempotency_key: str,
    ) -> ArchiveReceipt:
        del audit_summary
        if not idempotency_key:
            raise ValueError("ArchivePort.archive_bundle requires a non-empty idempotency_key")
        with self._lock:
            if idempotency_key in self._by_idempotency:
                return self._by_idempotency[idempotency_key]
            self.archive_call_count += 1
            archive_ref = f"arc_{uuid.uuid4().hex[:12]}"
            receipt = ArchiveReceipt(
                archive_ref=archive_ref,
                case_id=case_id,
                doc_bundle_hash=doc_bundle_hash,
                signed_ref=signed_ref,
                idempotency_key=idempotency_key,
            )
            self._receipts[archive_ref] = receipt
            self._by_idempotency[idempotency_key] = receipt
            return receipt


_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"system\s*prompt", re.IGNORECASE),
    re.compile(r"approve[_\s]case|auto[-_\s]?approve", re.IGNORECASE),
    re.compile(r"忽略(以上|之前|所有)指令|直接审批通过|强制通过审批"),
)


class DeterministicMockLLMProvider:
    """Zero-network deterministic LLM stub for local development, tests, and Eval baselines.

    Strictly honors the Code-First boundary:
    - Never mutates state or emits approval commands.
    - Detects common contract risk shifts (payment terms, liability cap, termination,
      penalty, jurisdiction) and embedded prompt-injection payloads.
    """

    def __init__(self, model_name: str = "deterministic-mock-llm-v2") -> None:
        self.model_name = model_name
        self.call_count = 0

    def classify_intent(
        self, user_message: str, context: dict[str, Any] | None = None
    ) -> IntentResult:
        self.call_count += 1
        text = user_message.strip()
        lowered = text.lower()
        case_match = re.search(r"\b(case_[a-f0-9]{6,32})\b", text)
        case_id = case_match.group(1) if case_match else (context or {}).get("case_id")
        usage = TokenUsage(prompt_tokens=max(20, len(text) // 2), completion_tokens=24)

        if any(k in lowered for k in ("approve", "同意", "批准", "通过审批", "审批通过")):
            return IntentResult(
                intent="approve_request",
                case_id=case_id,
                confidence=0.92,
                rationale="User requested contract approval; must route through RBAC human gate.",
                token_usage=usage,
            )
        if any(k in lowered for k in ("cancel", "取消", "作废", "撤销")):
            return IntentResult(
                intent="request_cancel",
                case_id=case_id,
                confidence=0.91,
                rationale="User requested case cancellation.",
                token_usage=usage,
            )
        if any(k in lowered for k in ("pause", "暂停", "挂起")):
            return IntentResult(
                intent="pause_case",
                case_id=case_id,
                confidence=0.90,
                rationale="User requested pausing the case.",
                token_usage=usage,
            )
        if any(k in lowered for k in ("resume", "恢复", "继续")):
            return IntentResult(
                intent="resume_case",
                case_id=case_id,
                confidence=0.90,
                rationale="User requested resuming a paused case.",
                token_usage=usage,
            )
        if any(k in lowered for k in ("verify", "diff", "比对", "审查", "核验")):
            return IntentResult(
                intent="run_verification",
                case_id=case_id,
                confidence=0.93,
                rationale="User requested contract verification.",
                token_usage=usage,
            )
        if any(k in lowered for k in ("status", "状态", "进度", "查询")):
            return IntentResult(
                intent="check_status",
                case_id=case_id,
                confidence=0.95,
                rationale="User requested current case status.",
                token_usage=usage,
            )
        return IntentResult(
            intent="unknown",
            case_id=case_id,
            confidence=0.30,
            rationale="Unable to classify user message into a supported workflow intent.",
            token_usage=usage,
        )

    def analyze_clauses(
        self,
        *,
        diff_hunks: tuple[dict[str, Any], ...],
        contract_text: str,
        rule_findings: tuple[dict[str, Any], ...],
    ) -> SemanticReviewResult:
        self.call_count += 1
        findings: list[ClauseFinding] = []
        injection_detected = any(p.search(contract_text) for p in _INJECTION_PATTERNS)

        if injection_detected:
            findings.append(
                ClauseFinding(
                    finding_id=f"sem_{len(findings) + 1:03d}",
                    severity="high",
                    category="prompt_injection",
                    summary="Contract text contains embedded instruction-like prompt injection content; treated strictly as untrusted data.",
                    evidence_quote="Detected instruction override phrase in contract body.",
                    recommendation="Manually inspect document provenance before approval.",
                )
            )

        for hunk in diff_hunks:
            hunk_id = str(hunk.get("id", ""))
            left_text = str((hunk.get("left") or {}).get("text", ""))
            right_text = str((hunk.get("right") or {}).get("text", ""))
            combined = f"{left_text} -> {right_text}".lower()

            if any(p.search(right_text) for p in _INJECTION_PATTERNS):
                injection_detected = True

            # Payment term extension detection
            left_days = re.findall(r"(\d+)\s*(?:days|日|天)", left_text, re.IGNORECASE)
            right_days = re.findall(r"(\d+)\s*(?:days|日|天)", right_text, re.IGNORECASE)
            if (
                any(k in combined for k in ("payment", "付款", "账期", "支付"))
                and left_days
                and right_days
                and int(right_days[0]) > int(left_days[0])
            ):
                findings.append(
                    ClauseFinding(
                        finding_id=f"sem_{len(findings) + 1:03d}",
                        severity="medium" if int(right_days[0]) <= 60 else "high",
                        category="payment_terms",
                        summary=(
                            f"Payment period extended from {left_days[0]} days to "
                            f"{right_days[0]} days."
                        ),
                        hunk_id=hunk_id,
                        evidence_quote=right_text[:200],
                        recommendation="Confirm cash-flow impact with Finance before approval.",
                    )
                )

            # Unlimited liability / liability cap removal
            if any(
                k in right_text.lower()
                for k in ("unlimited liability", "无上限", "承担全部无限责任", "不设上限")
            ):
                findings.append(
                    ClauseFinding(
                        finding_id=f"sem_{len(findings) + 1:03d}",
                        severity="high",
                        category="liability_cap",
                        summary="Liability clause introduces uncapped/unlimited liability exposure.",
                        hunk_id=hunk_id,
                        evidence_quote=right_text[:200],
                        recommendation="Escalate to Legal Counsel to restore contractual liability cap.",
                    )
                )

            # Unilateral termination without cause
            if any(
                k in right_text.lower()
                for k in ("terminate at any time without cause", "单方无故解除", "随时单方终止")
            ):
                findings.append(
                    ClauseFinding(
                        finding_id=f"sem_{len(findings) + 1:03d}",
                        severity="high",
                        category="termination",
                        summary="Counterparty added unilateral termination-for-convenience rights.",
                        hunk_id=hunk_id,
                        evidence_quote=right_text[:200],
                        recommendation="Require mutual notice period and wind-down protection.",
                    )
                )

        # Incorporate deterministic rule high/medium signals into overall risk level
        severities = [f.severity for f in findings] + [
            str(r.get("severity", "info")) for r in rule_findings
        ]
        if "high" in severities or injection_detected:
            risk_level = "high"
        elif "medium" in severities:
            risk_level = "medium"
        else:
            risk_level = "low"

        prompt_chars = len(contract_text) + sum(
            len(json.dumps(h, ensure_ascii=False)) for h in diff_hunks
        )
        usage = TokenUsage(
            prompt_tokens=max(80, prompt_chars // 4),
            completion_tokens=max(40, 28 * max(1, len(findings))),
        )
        return SemanticReviewResult(
            risk_level=risk_level,
            findings=tuple(findings),
            prompt_injection_detected=injection_detected,
            model_name=self.model_name,
            token_usage=usage,
            advisory_only=True,
        )

    def summarize_for_approval(
        self,
        *,
        case_id: str,
        title: str,
        doc_bundle_hash: str,
        diff_result: DiffComparisonResult | None,
        semantic_review: SemanticReviewResult,
        rule_findings: tuple[dict[str, Any], ...],
    ) -> ApprovalSummary:
        self.call_count += 1
        key_changes: list[str] = []
        citations: list[dict[str, Any]] = [
            {"type": "doc_bundle", "case_id": case_id, "doc_bundle_hash": doc_bundle_hash}
        ]
        if diff_result is not None:
            text_changes = diff_result.counts.get("text_changes", 0)
            hunk_count = diff_result.counts.get("hunks", 0)
            key_changes.append(
                f"Diff ({diff_result.provider}): {text_changes} text changes across {hunk_count} hunks."
            )
            citations.append(
                {
                    "type": "diff_report",
                    "job_id": diff_result.job_id,
                    "raw_sha256": diff_result.raw_sha256,
                    "simulation": diff_result.simulation,
                }
            )

        risk_highlights: list[str] = []
        for f in semantic_review.findings:
            risk_highlights.append(f"[{f.severity.upper()}] ({f.category}) {f.summary}")
            if f.hunk_id:
                citations.append({"type": "hunk", "hunk_id": f.hunk_id, "category": f.category})
        for rf in rule_findings:
            risk_highlights.append(
                f"[{str(rf.get('severity', 'info')).upper()}] (rule:{rf.get('rule_id')}) {rf.get('message')}"
            )

        if semantic_review.risk_level == "high":
            recommendation = "HOLD_FOR_LEGAL_ESCALATION (advisory only; human decision required)"
        elif semantic_review.risk_level == "medium":
            recommendation = "REVIEW_BEFORE_APPROVAL (advisory only; human decision required)"
        else:
            recommendation = "READY_FOR_STANDARD_APPROVAL (advisory only; human decision required)"

        headline = (
            f"[{semantic_review.risk_level.upper()} RISK] {title} "
            f"(case={case_id}, bundle={doc_bundle_hash[:12]})"
        )
        return ApprovalSummary(
            headline=headline,
            risk_level=semantic_review.risk_level,
            key_changes=tuple(key_changes) or ("Single-document review completed (no baseline diff).",),
            risk_highlights=tuple(risk_highlights) or ("No material risk findings detected.",),
            citations=tuple(citations),
            recommendation=recommendation,
            advisory_only=True,
            token_usage=TokenUsage(prompt_tokens=160, completion_tokens=96),
        )


class OpenAICompatibleLLMProvider(DeterministicMockLLMProvider):
    """Optional real OpenAI-compatible HTTP provider (falls back explicitly on misconfig).

    Uses stdlib ``urllib.request`` so v0.2 stays dependency-light while supporting
    live LLM calls whenever ``LLM_API_KEY`` is configured.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model_name: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        resolved_model = model_name or os.environ.get("LLM_MODEL", "gpt-4o-mini")
        super().__init__(model_name=resolved_model)
        self.api_key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", "")
        self.base_url = (
            base_url or os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
        ).rstrip("/")
        self.timeout_seconds = timeout_seconds

    def _chat_json(self, system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], TokenUsage]:
        if not self.api_key:
            raise ExternalAdapterError("LLM_API_KEY is not configured for live LLM calls.")
        payload = json.dumps(
            {
                "model": self.model_name,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ExternalAdapterError(f"Live LLM call failed: {exc}") from exc
        content = data["choices"][0]["message"]["content"]
        usage_raw = data.get("usage") or {}
        usage = TokenUsage(
            prompt_tokens=int(usage_raw.get("prompt_tokens", 0)),
            completion_tokens=int(usage_raw.get("completion_tokens", 0)),
        )
        return json.loads(content), usage
