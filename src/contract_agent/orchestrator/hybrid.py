"""Code-First Hybrid Orchestrator (v0.2).

Code owns:
- Deterministic state machine transitions & epoch fencing
- Local document staging & SHA-256 registration
- Parallel verification execution (Diff + Deterministic Rules -> LLM Semantic Review)
- External system Port/Adapter coordination (CLM / E-Sign / Archive) with idempotency

LLM owns ONLY:
- Natural-language intent classification (never directly executes approval/signing)
- Semantic clause risk analysis over bounded diff hunks
- Evidence-cited approval summary generation (always ``advisory_only=True``)
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from contract_agent.chunking import (
    ClauseChunker,
    CrossDocumentChecker,
    DocumentTextExtractor,
    IsolatedDocumentContext,
    OCRProviderPort,
    TaskCheckpointStore,
    TokenBudgetGate,
)
from contract_agent.domain import (
    CaseMutationResult,
    CaseState,
    ContractCase,
    PreconditionFailedError,
    SubTaskSpec,
    SubTaskStatus,
)
from contract_agent.orchestrator.models import (
    DocumentInput,
    IntentDispatchResult,
    RuleCheckFinding,
    VerificationRunResult,
)
from contract_agent.orchestrator.rules import run_deterministic_rule_checks
from contract_agent.ports.contracts import (
    ArchivePort,
    ArchiveReceipt,
    ContractSystemPort,
    DiffComparisonResult,
    DiffEnginePort,
    ESignEnvelope,
    ESignPort,
    LLMProviderPort,
    SemanticReviewResult,
)
from contract_agent.state_machine import StateMachineEngine


class CodeFirstOrchestrator:
    """Deterministic workflow orchestrator with strictly bounded LLM semantic stages."""

    def __init__(
        self,
        *,
        state_machine: StateMachineEngine,
        diff_engine: DiffEnginePort,
        llm_provider: LLMProviderPort,
        contract_system: ContractSystemPort,
        esign_port: ESignPort,
        archive_port: ArchivePort,
        document_store_dir: str | Path,
        max_workers: int = 4,
        ocr_provider: OCRProviderPort | None = None,
        checkpoint_store: TaskCheckpointStore | None = None,
        clause_chunker: ClauseChunker | None = None,
        token_budget_gate: TokenBudgetGate | None = None,
        cross_doc_checker: CrossDocumentChecker | None = None,
    ) -> None:
        self.sm = state_machine
        self.diff_engine = diff_engine
        self.llm = llm_provider
        self.contract_system = contract_system
        self.esign = esign_port
        self.archive = archive_port
        self.document_store_dir = Path(document_store_dir).resolve()
        self.document_store_dir.mkdir(parents=True, exist_ok=True)
        self.max_workers = max_workers
        self.ocr_provider = ocr_provider
        self.text_extractor = DocumentTextExtractor(ocr_provider=ocr_provider)
        self.checkpoint_store = checkpoint_store or TaskCheckpointStore(
            state_machine.db
        )
        self.clause_chunker = clause_chunker or ClauseChunker()
        self.token_budget_gate = token_budget_gate or TokenBudgetGate()
        self.cross_doc_checker = cross_doc_checker or CrossDocumentChecker()

    # ------------------------------------------------------------------
    # Document Staging & Registration
    # ------------------------------------------------------------------

    def _stage_document(
        self, case_id: str, doc_role: str, filename: str, content: bytes
    ) -> Path:
        digest = hashlib.sha256(content).hexdigest()
        suffix = Path(filename).suffix.lower() or ".txt"
        safe_role = "".join(c if c.isalnum() or c in "-_" else "_" for c in doc_role)
        target_dir = self.document_store_dir / case_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{safe_role}_{digest[:16]}{suffix}"
        if not target_path.exists():
            target_path.write_bytes(content)
        return target_path

    def _resolve_staged_path(self, case_id: str, doc_role: str, sha256: str) -> Path | None:
        target_dir = self.document_store_dir / case_id
        if not target_dir.exists():
            return None
        safe_role = "".join(c if c.isalnum() or c in "-_" else "_" for c in doc_role)
        prefix = f"{safe_role}_{sha256[:16]}"
        for candidate in sorted(target_dir.iterdir()):
            if candidate.is_file() and candidate.name.startswith(prefix):
                return candidate
        return None

    def ingest_from_contract_system(
        self,
        *,
        external_contract_id: str,
        actor_id: str,
        idempotency_key: str | None = None,
    ) -> ContractCase:
        """Pull contract metadata and document blobs from ContractSystemPort into a case."""
        record = self.contract_system.get_contract_record(external_contract_id)
        created = self.sm.create_case(
            title=record.title,
            actor_id=actor_id,
            metadata={
                "external_contract_id": record.external_contract_id,
                "counterparty": record.counterparty,
                "contract_value": record.contract_value,
                "currency": record.currency,
            },
            idempotency_key=f"{idempotency_key}:create" if idempotency_key else None,
        )
        case = created.case
        for doc_role, doc_uri in sorted(record.documents.items()):
            content = self.contract_system.fetch_document_bytes(doc_uri)
            filename = Path(doc_uri).name or f"{doc_role}.txt"
            self._stage_document(case.case_id, doc_role, filename, content)
            reg = self.sm.register_document(
                case_id=case.case_id,
                doc_role=doc_role,
                filename=filename,
                content=content,
                actor_id=actor_id,
                idempotency_key=(
                    f"{idempotency_key}:doc:{doc_role}" if idempotency_key else None
                ),
            )
            case = reg.case
        return case

    # ------------------------------------------------------------------
    # Deterministic Parallel Verification Pipeline
    # ------------------------------------------------------------------

    def run_verification(
        self,
        *,
        case_id: str,
        actor_id: str,
        documents: Sequence[DocumentInput] = (),
        baseline_role: str = "baseline_template",
        main_role: str = "main_contract",
        idempotency_key: str | None = None,
    ) -> VerificationRunResult:
        """Run deterministic Code-First parallel verification and advance to REVIEW_PENDING."""
        t0 = time.perf_counter()
        llm_calls = 0
        total_tokens = 0

        # 1. Stage & register any newly supplied documents (may trigger SHA-256 cascade invalidation)
        for doc in documents:
            self._stage_document(case_id, doc.doc_role, doc.filename, doc.content)
            self.sm.register_document(
                case_id=case_id,
                doc_role=doc.doc_role,
                filename=doc.filename,
                content=doc.content,
                actor_id=actor_id,
                idempotency_key=(
                    f"{idempotency_key}:doc:{doc.doc_role}" if idempotency_key else None
                ),
            )

        case = self.sm.get_case(case_id)
        if case.state == CaseState.DRAFT:
            case = self.sm.start_ingesting(
                case_id=case_id,
                actor_id=actor_id,
                expected_epoch=case.epoch,
            ).case

        active_docs = {
            d.doc_role: d for d in self.sm.list_documents(case_id, active_only=True)
        }
        if not active_docs:
            raise PreconditionFailedError(
                case_id, "at least one active document is required for verification"
            )

        has_diff_pair = baseline_role in active_docs and main_role in active_docs
        supplement_roles = sorted(
            role for role in active_docs if role not in {baseline_role, main_role}
        )
        has_cross_doc = main_role in active_docs and bool(supplement_roles)

        required_types: list[str] = []
        if has_diff_pair:
            required_types.append("diff_compare")
        if has_cross_doc:
            required_types.append("cross_doc_check")
        required_types.extend(["deterministic_rules", "llm_semantic_review"])

        # 2. Enter VERIFYING or resume partial work inside VERIFYING (reusing valid subtasks)
        reused_types: list[str] = []
        cached_results: dict[str, dict[str, Any]] = {}
        active_subtasks_by_type: dict[str, str] = {}

        if case.state == CaseState.INGESTING:
            specs = [SubTaskSpec(task_type=t, required=True) for t in required_types]
            batch = self.sm.start_verifying(
                case_id=case_id,
                task_specs=specs,
                actor_id=actor_id,
                expected_epoch=case.epoch,
            )
            case = batch.case
            for st in batch.subtasks:
                active_subtasks_by_type[st.task_type] = st.subtask_id
        elif case.state == CaseState.VERIFYING:
            existing = self.sm.list_subtasks(case_id)
            valid_done = {
                st.task_type: st
                for st in existing
                if st.doc_bundle_hash == case.doc_bundle_hash
                and st.status == SubTaskStatus.COMPLETED
                and st.is_valid
            }
            missing_specs: list[SubTaskSpec] = []
            for t in required_types:
                if t in valid_done:
                    reused_types.append(t)
                    cached_results[t] = dict(valid_done[t].result or {})
                else:
                    missing_specs.append(SubTaskSpec(task_type=t, required=True))
            if missing_specs:
                batch = self.sm.dispatch_subtasks(
                    case_id=case_id,
                    task_specs=missing_specs,
                    actor_id=actor_id,
                    expected_epoch=case.epoch,
                )
                for st in batch.subtasks:
                    active_subtasks_by_type[st.task_type] = st.subtask_id
        else:
            raise PreconditionFailedError(
                case_id,
                f"run_verification requires case in DRAFT/INGESTING/VERIFYING, got {case.state.value}",
            )

        verifying_epoch = case.epoch

        # Extract isolated text contexts for every active document (with OCR fallback).
        doc_contexts: dict[str, IsolatedDocumentContext] = {}
        ocr_reports: dict[str, dict[str, Any]] = {}
        ocr_rule_findings: list[RuleCheckFinding] = []
        for role, doc_rec in sorted(active_docs.items()):
            staged = self._resolve_staged_path(case_id, doc_rec.doc_role, doc_rec.sha256)
            raw_bytes = staged.read_bytes() if staged is not None and staged.exists() else b""
            report = self.text_extractor.extract(
                filename=doc_rec.filename, raw_bytes=raw_bytes
            )
            ocr_reports[role] = report.to_dict()
            doc_contexts[role] = IsolatedDocumentContext(
                case_id=case_id,
                doc_role=role,
                filename=doc_rec.filename,
                doc_sha256=doc_rec.sha256,
                extracted_text=report.text,
                used_ocr=report.used_ocr,
                ocr_confidence=report.ocr_confidence,
                warnings=report.warnings,
            )
            if report.status == "OCR_REQUIRED_UNRESOLVED":
                ocr_rule_findings.append(
                    RuleCheckFinding(
                        rule_id=f"RULE_OCR_UNRESOLVED:{role}",
                        severity="high",
                        message=(
                            f"Scanned/unreadable document '{doc_rec.filename}' ({role}) "
                            "could not be extracted via OCR; manual visual review required."
                        ),
                        evidence="; ".join(report.warnings)[:200],
                    )
                )
            elif report.status == "OCR_LOW_CONFIDENCE":
                ocr_rule_findings.append(
                    RuleCheckFinding(
                        rule_id=f"RULE_OCR_LOW_CONFIDENCE:{role}",
                        severity="medium",
                        message=(
                            f"OCR confidence ({report.ocr_confidence}) for '{doc_rec.filename}' ({role}) "
                            f"is below threshold (pages={list(report.low_confidence_pages)})."
                        ),
                        evidence="; ".join(report.warnings)[:200],
                    )
                )

        # Clause-level chunking + TokenBudgetGate + Task-level Checkpoint scan per isolated doc.
        chunk_plans: dict[str, dict[str, Any]] = {}
        checkpoints_reused = 0
        chunk_rule_findings: list[RuleCheckFinding] = []
        review_roles = [r for r in sorted(doc_contexts) if r != baseline_role] or sorted(
            doc_contexts
        )
        for role in review_roles:
            ctx = doc_contexts[role]
            chunks = self.clause_chunker.chunk_document(
                doc_role=role, text=ctx.extracted_text
            )
            plan = self.token_budget_gate.plan(doc_role=role, chunks=chunks)
            chunk_plans[role] = plan.to_dict()

            if plan.budget_degraded:
                chunk_rule_findings.append(
                    RuleCheckFinding(
                        rule_id=f"RULE_TOKEN_BUDGET_DEGRADED:{role}",
                        severity="medium",
                        message=(
                            f"Long contract '{ctx.filename}' ({plan.total_estimated_tokens} tokens) "
                            f"exceeded Token budget ({self.token_budget_gate.max_total_tokens}); "
                            f"prioritized {len(plan.selected_batches)} high-risk batches and deferred "
                            f"{len(plan.deferred_chunks)} low-priority clauses."
                        ),
                        evidence=", ".join(c.chunk_id for c in plan.deferred_chunks[:8]),
                    )
                )

            existing_ckpts = self.checkpoint_store.load_checkpoints(
                case_id=case_id,
                doc_role=role,
                doc_sha256=ctx.doc_sha256,
                stage="chunk_rule_scan",
            )
            for batch in plan.selected_batches:
                for chunk in batch.chunks:
                    if chunk.chunk_id in existing_ckpts:
                        checkpoints_reused += 1
                        saved = existing_ckpts[chunk.chunk_id].output
                        for item in saved.get("findings", []):
                            chunk_rule_findings.append(RuleCheckFinding(**item))
                    else:
                        found_in_chunk = run_deterministic_rule_checks(
                            contract_text=chunk.text,
                            metadata=case.metadata if role == main_role else None,
                        )
                        self.checkpoint_store.save_checkpoint(
                            case_id=case_id,
                            doc_role=role,
                            doc_sha256=ctx.doc_sha256,
                            chunk_id=chunk.chunk_id,
                            stage="chunk_rule_scan",
                            epoch=verifying_epoch,
                            output={
                                "heading": chunk.heading,
                                "findings": [f.to_dict() for f in found_in_chunk],
                            },
                        )
                        chunk_rule_findings.extend(found_in_chunk)

        main_ctx = doc_contexts.get(main_role) or next(iter(doc_contexts.values()))
        contract_text = main_ctx.extracted_text

        # 3. Stage A (Parallel): Diff comparison + Cross-document check + Deterministic rule checks
        diff_result: DiffComparisonResult | None = None
        cross_doc_result: dict[str, Any] | None = None
        rule_findings: tuple[RuleCheckFinding, ...] = ()

        def _exec_diff() -> DiffComparisonResult:
            sid = active_subtasks_by_type["diff_compare"]
            self.sm.start_subtask(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                actor_id="worker_diff",
            )
            left_doc = active_docs[baseline_role]
            right_doc = active_docs[main_role]
            left_path = self._resolve_staged_path(
                case_id, left_doc.doc_role, left_doc.sha256
            )
            right_path = self._resolve_staged_path(
                case_id, right_doc.doc_role, right_doc.sha256
            )
            if left_path is None or right_path is None:
                raise PreconditionFailedError(
                    case_id, "staged document files missing for diff comparison"
                )
            res = self.diff_engine.compare_documents(left_path, right_path)
            self.sm.submit_subtask_result(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                status=SubTaskStatus.COMPLETED,
                result=res.to_dict(),
                actor_id="worker_diff",
            )
            return res

        def _exec_cross_doc() -> dict[str, Any]:
            sid = active_subtasks_by_type["cross_doc_check"]
            self.sm.start_subtask(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                actor_id="worker_cross_doc",
            )
            audit = self.cross_doc_checker.compare_main_and_supplements(
                main_context=doc_contexts[main_role],
                supplement_contexts=tuple(doc_contexts[r] for r in supplement_roles),
            )
            payload = audit.to_dict()
            self.sm.submit_subtask_result(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                status=SubTaskStatus.COMPLETED,
                result=payload,
                actor_id="worker_cross_doc",
            )
            return payload

        def _exec_rules(warnings: tuple[str, ...] = ()) -> tuple[RuleCheckFinding, ...]:
            sid = active_subtasks_by_type["deterministic_rules"]
            self.sm.start_subtask(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                actor_id="worker_rules",
            )
            base_found = run_deterministic_rule_checks(
                contract_text=contract_text,
                diff_warnings=warnings,
                metadata=case.metadata,
            )
            # Deduplicate combined document + chunk + OCR rule findings cleanly.
            deduped: dict[tuple[str, str], RuleCheckFinding] = {}
            for item in (*base_found, *chunk_rule_findings, *ocr_rule_findings):
                deduped[(item.rule_id, item.message)] = item
            found = tuple(deduped.values())
            self.sm.submit_subtask_result(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                status=SubTaskStatus.COMPLETED,
                result={"findings": [f.to_dict() for f in found]},
                actor_id="worker_rules",
            )
            return found

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            diff_future = (
                pool.submit(_exec_diff)
                if "diff_compare" in active_subtasks_by_type
                else None
            )
            cross_doc_future = (
                pool.submit(_exec_cross_doc)
                if "cross_doc_check" in active_subtasks_by_type
                else None
            )
            rules_future = (
                pool.submit(_exec_rules)
                if "deterministic_rules" in active_subtasks_by_type
                else None
            )

            if diff_future is not None:
                diff_result = diff_future.result()
            elif "diff_compare" in cached_results:
                raw = cached_results["diff_compare"]
                diff_result = DiffComparisonResult(
                    job_id=raw["job_id"],
                    provider=raw["provider"],
                    simulation=bool(raw["simulation"]),
                    raw_sha256=raw["raw_sha256"],
                    counts=dict(raw["counts"]),
                    hunks=tuple(raw["hunks"]),
                    warnings=tuple(raw["warnings"]),
                    artifacts=dict(raw["artifacts"]),
                    business_verdict=raw.get("business_verdict", "not_evaluated"),
                )

            if cross_doc_future is not None:
                cross_doc_result = cross_doc_future.result()
            elif "cross_doc_check" in cached_results:
                cross_doc_result = dict(cached_results["cross_doc_check"])

            if rules_future is not None:
                rule_findings = rules_future.result()
            elif "deterministic_rules" in cached_results:
                rule_findings = tuple(
                    RuleCheckFinding(**item)
                    for item in cached_results["deterministic_rules"].get("findings", [])
                )

        if cross_doc_result and cross_doc_result.get("conflicts"):
            cross_findings = [
                RuleCheckFinding(
                    rule_id=c["conflict_id"],
                    severity=c["severity"],
                    message=c["summary"],
                    evidence=f"{c['main_evidence']} vs {c['supplement_evidence']}",
                )
                for c in cross_doc_result["conflicts"]
            ]
            rule_findings = tuple([*rule_findings, *cross_findings])

        # 4. Stage B (Bounded LLM Semantic Clause Review): receives structured hunks + rule signals
        if "llm_semantic_review" in active_subtasks_by_type:
            sid = active_subtasks_by_type["llm_semantic_review"]
            self.sm.start_subtask(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                actor_id="worker_llm_semantic",
            )
            semantic_review = self.llm.analyze_clauses(
                diff_hunks=diff_result.hunks if diff_result else (),
                contract_text=contract_text,
                rule_findings=tuple(r.to_dict() for r in rule_findings),
            )
            llm_calls += 1
            total_tokens += semantic_review.token_usage.total_tokens
            self.sm.submit_subtask_result(
                case_id=case_id,
                subtask_id=sid,
                expected_epoch=verifying_epoch,
                status=SubTaskStatus.COMPLETED,
                result=semantic_review.to_dict(),
                actor_id="worker_llm_semantic",
            )
        else:
            raw_sem = cached_results["llm_semantic_review"]
            from contract_agent.ports.contracts import ClauseFinding, TokenUsage

            semantic_review = SemanticReviewResult(
                risk_level=raw_sem["risk_level"],
                findings=tuple(
                    ClauseFinding(**f) for f in raw_sem.get("findings", [])
                ),
                prompt_injection_detected=bool(
                    raw_sem.get("prompt_injection_detected", False)
                ),
                model_name=raw_sem.get("model_name", "cached"),
                token_usage=TokenUsage(),
                advisory_only=True,
            )

        # 5. Stage C (Bounded LLM Approval Summary): strictly advisory_only=True
        assert case.doc_bundle_hash is not None
        approval_summary = self.llm.summarize_for_approval(
            case_id=case_id,
            title=case.title,
            doc_bundle_hash=case.doc_bundle_hash,
            diff_result=diff_result,
            semantic_review=semantic_review,
            rule_findings=tuple(r.to_dict() for r in rule_findings),
        )
        llm_calls += 1
        total_tokens += approval_summary.token_usage.total_tokens

        # 6. Deterministic state machine completion gate (VERIFYING -> REVIEW_PENDING)
        completed_case = self.sm.complete_verification(
            case_id=case_id,
            actor_id=actor_id,
            expected_epoch=verifying_epoch,
        ).case

        # 7. Sync read-only status back to external Contract System
        self.contract_system.sync_case_status(
            completed_case.case_id,
            completed_case.state.value,
            {
                "risk_level": approval_summary.risk_level,
                "headline": approval_summary.headline,
                "doc_bundle_hash": completed_case.doc_bundle_hash,
            },
        )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return VerificationRunResult(
            case=completed_case,
            diff_result=diff_result,
            rule_findings=rule_findings,
            semantic_review=semantic_review,
            approval_summary=approval_summary,
            elapsed_ms=elapsed_ms,
            llm_calls=llm_calls,
            total_tokens=total_tokens,
            reused_subtasks=tuple(reused_types),
            chunk_plans=chunk_plans,
            checkpoints_reused=checkpoints_reused,
            cross_doc_result=cross_doc_result,
            ocr_reports=ocr_reports,
        )

    # ------------------------------------------------------------------
    # Controlled External Lifecycle Coordination (Approve / Sign / Archive / Cancel)
    # ------------------------------------------------------------------

    def start_signing_with_esign(
        self,
        *,
        case_id: str,
        actor_id: str,
        signers: Sequence[str],
        idempotency_key: str,
        expected_epoch: int | None = None,
    ) -> tuple[CaseMutationResult, ESignEnvelope]:
        """Coordinate ESignPort envelope creation with state machine APPROVED -> SIGNING."""
        if not idempotency_key:
            raise ValueError("start_signing_with_esign requires a non-empty idempotency_key")
        case = self.sm.get_case(case_id)
        if case.state not in {CaseState.APPROVED, CaseState.SIGNING}:
            res = self.sm.start_signing(
                case_id=case_id,
                actor_id=actor_id,
                expected_epoch=expected_epoch,
                idempotency_key=idempotency_key,
            )
            env = self.esign.get_envelope_status(res.case.signing_external_ref or "")
            return res, env

        if case.state == CaseState.APPROVED and expected_epoch is not None and case.epoch != expected_epoch:
            # Fresh non-replay stale epoch attempt: delegate to state machine to audit & raise.
            self.sm.start_signing(
                case_id=case_id,
                actor_id=actor_id,
                expected_epoch=expected_epoch,
                idempotency_key=idempotency_key,
            )

        assert case.doc_bundle_hash is not None
        envelope = self.esign.create_envelope(
            case_id=case_id,
            doc_bundle_hash=case.doc_bundle_hash,
            signers=tuple(signers),
            idempotency_key=f"{idempotency_key}:esign",
        )
        res = self.sm.start_signing(
            case_id=case_id,
            actor_id=actor_id,
            external_ref=envelope.envelope_id,
            expected_epoch=expected_epoch,
            idempotency_key=idempotency_key,
        )
        if not res.idempotent_replay:
            self.contract_system.sync_case_status(
                case_id,
                res.case.state.value,
                {"envelope_id": envelope.envelope_id},
            )
        return res, envelope

    def archive_signed_case(
        self,
        *,
        case_id: str,
        actor_id: str,
        idempotency_key: str,
        expected_epoch: int | None = None,
    ) -> tuple[CaseMutationResult, ArchiveReceipt]:
        """Coordinate ArchivePort storage with state machine SIGNING -> ARCHIVED."""
        if not idempotency_key:
            raise ValueError("archive_signed_case requires a non-empty idempotency_key")
        case = self.sm.get_case(case_id)
        if case.state != CaseState.SIGNING and case.state != CaseState.ARCHIVED:
            res = self.sm.archive_case(
                case_id=case_id,
                actor_id=actor_id,
                expected_epoch=expected_epoch,
                idempotency_key=idempotency_key,
            )
            raise PreconditionFailedError(case_id, f"unexpected state {res.case.state}")

        assert case.doc_bundle_hash is not None
        audit_count = len(self.sm.list_audit_events(case_id))
        receipt = self.archive.archive_bundle(
            case_id=case_id,
            doc_bundle_hash=case.doc_bundle_hash,
            signed_ref=case.signing_external_ref or "",
            audit_summary={"audit_event_count": audit_count, "epoch": case.epoch},
            idempotency_key=f"{idempotency_key}:archive",
        )
        res = self.sm.archive_case(
            case_id=case_id,
            actor_id=actor_id,
            archive_ref=receipt.archive_ref,
            expected_epoch=expected_epoch,
            idempotency_key=idempotency_key,
        )
        if not res.idempotent_replay:
            self.contract_system.sync_case_status(
                case_id,
                res.case.state.value,
                {"archive_ref": receipt.archive_ref},
            )
        return res, receipt

    def cancel_case_safely(
        self,
        *,
        case_id: str,
        actor_id: str,
        reason: str = "",
        force: bool = False,
        idempotency_key: str | None = None,
    ) -> CaseMutationResult:
        """Two-phase cancel that also withdraws any active e-sign envelope."""
        before = self.sm.get_case(case_id)
        cancelling = self.sm.request_cancel(
            case_id=case_id,
            actor_id=actor_id,
            reason=reason,
            idempotency_key=f"{idempotency_key}:req" if idempotency_key else None,
        )
        if before.state == CaseState.SIGNING and before.signing_external_ref:
            self.esign.cancel_envelope(
                envelope_id=before.signing_external_ref,
                reason=reason,
                idempotency_key=f"{idempotency_key or case_id}:esign_cancel",
            )
        if cancelling.case.state == CaseState.CANCELLING:
            return self.sm.finalize_cancel(
                case_id=case_id,
                actor_id=actor_id,
                force=force,
                idempotency_key=f"{idempotency_key}:fin" if idempotency_key else None,
            )
        return cancelling

    # ------------------------------------------------------------------
    # Bounded Natural-Language Intent Routing
    # ------------------------------------------------------------------

    def handle_user_message(
        self,
        *,
        user_message: str,
        actor_id: str,
        case_id: str | None = None,
    ) -> IntentDispatchResult:
        """Use LLM only for intent parsing; deterministic code enforces safety boundaries."""
        intent = self.llm.classify_intent(
            user_message, context={"case_id": case_id} if case_id else None
        )
        resolved_case_id = intent.case_id or case_id

        if intent.intent == "approve_request":
            # HARD GUARDRAIL: Free-form LLM intent NEVER auto-approves contracts!
            return IntentDispatchResult(
                intent=intent,
                action_taken="blocked_requires_explicit_human_approval",
                requires_explicit_approval=True,
                payload={
                    "case_id": resolved_case_id,
                    "message": (
                        "Approval cannot be executed via natural-language LLM routing. "
                        "Use the authenticated approve_case endpoint with an approver role "
                        "and idempotency_key."
                    ),
                },
            )

        if not resolved_case_id:
            return IntentDispatchResult(
                intent=intent,
                action_taken="missing_case_id",
                requires_explicit_approval=False,
                payload={"message": "Please specify a valid case_id."},
            )

        if intent.intent == "check_status":
            case = self.sm.get_case(resolved_case_id)
            return IntentDispatchResult(
                intent=intent,
                action_taken="returned_case_status",
                requires_explicit_approval=False,
                payload={"case": case.to_dict()},
            )

        if intent.intent == "pause_case":
            res = self.sm.pause_case(
                case_id=resolved_case_id,
                actor_id=actor_id,
                reason="requested via user intent",
            )
            return IntentDispatchResult(
                intent=intent,
                action_taken="paused_case",
                requires_explicit_approval=False,
                payload={"case": res.case.to_dict()},
            )

        if intent.intent == "resume_case":
            res = self.sm.resume_case(case_id=resolved_case_id, actor_id=actor_id)
            return IntentDispatchResult(
                intent=intent,
                action_taken="resumed_case",
                requires_explicit_approval=False,
                payload={"case": res.case.to_dict()},
            )

        if intent.intent == "request_cancel":
            res = self.sm.request_cancel(
                case_id=resolved_case_id,
                actor_id=actor_id,
                reason="requested via user intent",
            )
            return IntentDispatchResult(
                intent=intent,
                action_taken="cancel_requested",
                requires_explicit_approval=False,
                payload={"case": res.case.to_dict()},
            )

        if intent.intent == "run_verification":
            run = self.run_verification(case_id=resolved_case_id, actor_id=actor_id)
            return IntentDispatchResult(
                intent=intent,
                action_taken="verification_completed",
                requires_explicit_approval=False,
                payload=run.to_dict(),
            )

        return IntentDispatchResult(
            intent=intent,
            action_taken="unhandled_intent",
            requires_explicit_approval=False,
            payload={"case_id": resolved_case_id},
        )
