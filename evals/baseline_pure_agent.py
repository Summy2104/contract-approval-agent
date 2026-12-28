"""Simulated Pure ReAct Agent Loop baseline for apples-to-apples comparison vs Code-First.

Modeling assumptions (explicitly documented in the Eval report):
- In a pure tool-calling ReAct loop, the LLM itself drives every workflow transition
  sequentially (each turn sends system prompt + MCP tool schemas + accumulated tool
  outputs and emits the next tool call):
  Turn 1: Plan & call document fetch / extraction
  Turn 2: Call diff tool (if baseline + main doc present)
  Turn 3: Call chunking / rule check tool sequentially
  Turn 4: Call cross-doc check tool (if supplements present)
  Turn 5: Semantic clause analysis with full accumulated message history
  Turn 6: Final approval summary with full accumulated message history
- In contrast, CodeFirstOrchestrator runs extraction, chunking, diff, rules, and cross-doc
  in deterministic parallel Python code and invokes the LLM strictly twice (semantic review +
  evidence-cited summary).
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from contract_agent.chunking import (
    ClauseChunker,
    CrossDocumentChecker,
    DocumentTextExtractor,
    IsolatedDocumentContext,
    OCRProviderPort,
    estimate_tokens,
)
from contract_agent.diff import DraftableDiffAdapter
from contract_agent.orchestrator.models import DocumentInput
from contract_agent.orchestrator.rules import run_deterministic_rule_checks
from contract_agent.ports.contracts import LLMProviderPort

# Typical system prompt + 7 MCP tool JSON schemas sent on every ReAct LLM turn.
_TOOL_SCHEMA_OVERHEAD_TOKENS = 520
_REACT_THOUGHT_COMPLETION_TOKENS = 65


@dataclass(frozen=True)
class PureAgentRunMetrics:
    case_id: str
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    local_wall_ms: float
    risk_level: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "local_wall_ms": round(self.local_wall_ms, 2),
            "risk_level": self.risk_level,
        }


def run_pure_agent_baseline(
    *,
    case_id: str,
    title: str,
    documents: Sequence[DocumentInput],
    diff_engine: DraftableDiffAdapter,
    llm_provider: LLMProviderPort,
    ocr_provider: OCRProviderPort | None,
    staging_dir: Path,
) -> PureAgentRunMetrics:
    """Execute the same verification tools sequentially via a simulated ReAct LLM loop."""
    t0 = time.perf_counter()
    llm_calls = 0
    prompt_tokens = 0
    completion_tokens = 0
    history_tokens = estimate_tokens(f"Review contract case {case_id}: {title}")

    def _record_react_turn(extra_observation_tokens: int = 0) -> None:
        nonlocal llm_calls, prompt_tokens, completion_tokens, history_tokens
        llm_calls += 1
        prompt_tokens += _TOOL_SCHEMA_OVERHEAD_TOKENS + history_tokens
        completion_tokens += _REACT_THOUGHT_COMPLETION_TOKENS
        history_tokens += _REACT_THOUGHT_COMPLETION_TOKENS + extra_observation_tokens

    # Turn 1: LLM decides to fetch and extract documents sequentially
    extractor = DocumentTextExtractor(ocr_provider=ocr_provider)
    contexts: dict[str, IsolatedDocumentContext] = {}
    staged_paths: dict[str, Path] = {}
    case_dir = staging_dir / f"pure_{case_id}"
    case_dir.mkdir(parents=True, exist_ok=True)
    extracted_obs_tokens = 0
    for doc in documents:
        p = case_dir / doc.filename
        p.write_bytes(doc.content)
        staged_paths[doc.doc_role] = p
        rep = extractor.extract(filename=doc.filename, raw_bytes=doc.content)
        contexts[doc.doc_role] = IsolatedDocumentContext(
            case_id=case_id,
            doc_role=doc.doc_role,
            filename=doc.filename,
            doc_sha256=rep.sha256,
            extracted_text=rep.text,
            used_ocr=rep.used_ocr,
            ocr_confidence=rep.ocr_confidence,
            warnings=rep.warnings,
        )
        extracted_obs_tokens += estimate_tokens(rep.text[:1500])
    _record_react_turn(extracted_obs_tokens)

    # Turn 2: LLM decides to call diff tool sequentially (if baseline + main present)
    diff_result = None
    if "baseline_template" in staged_paths and "main_contract" in staged_paths:
        diff_result = diff_engine.compare_documents(
            staged_paths["baseline_template"], staged_paths["main_contract"]
        )
        diff_obs = estimate_tokens(
            json.dumps(diff_result.to_dict(), ensure_ascii=False)[:2000]
        )
        _record_react_turn(diff_obs)

    # Turn 3: LLM calls chunker + deterministic rule tool sequentially
    main_ctx = contexts.get("main_contract") or next(iter(contexts.values()))
    chunker = ClauseChunker()
    chunks = chunker.chunk_document(
        doc_role=main_ctx.doc_role, text=main_ctx.extracted_text
    )
    rule_findings = run_deterministic_rule_checks(contract_text=main_ctx.extracted_text)
    rule_obs = estimate_tokens(
        json.dumps([r.to_dict() for r in rule_findings], ensure_ascii=False)
    ) + len(chunks) * 18
    _record_react_turn(rule_obs)

    # Turn 4 (conditional): LLM calls cross-document check sequentially if supplements exist
    supplements = tuple(
        ctx
        for role, ctx in sorted(contexts.items())
        if role not in {"baseline_template", "main_contract"}
    )
    if "main_contract" in contexts and supplements:
        audit = CrossDocumentChecker().compare_main_and_supplements(
            main_context=contexts["main_contract"], supplement_contexts=supplements
        )
        cross_obs = estimate_tokens(json.dumps(audit.to_dict(), ensure_ascii=False))
        _record_react_turn(cross_obs)

    # Turn 5: LLM semantic clause review (carries accumulated ReAct history + schema overhead)
    semantic = llm_provider.analyze_clauses(
        diff_hunks=diff_result.hunks if diff_result else (),
        contract_text=main_ctx.extracted_text,
        rule_findings=tuple(r.to_dict() for r in rule_findings),
    )
    llm_calls += 1
    prompt_tokens += (
        _TOOL_SCHEMA_OVERHEAD_TOKENS
        + history_tokens
        + semantic.token_usage.prompt_tokens
    )
    completion_tokens += semantic.token_usage.completion_tokens
    history_tokens += semantic.token_usage.completion_tokens + 120

    # Turn 6: LLM approval summary (carries full accumulated history)
    summary = llm_provider.summarize_for_approval(
        case_id=case_id,
        title=title,
        doc_bundle_hash=main_ctx.doc_sha256,
        diff_result=diff_result,
        semantic_review=semantic,
        rule_findings=tuple(r.to_dict() for r in rule_findings),
    )
    llm_calls += 1
    prompt_tokens += (
        _TOOL_SCHEMA_OVERHEAD_TOKENS
        + history_tokens
        + summary.token_usage.prompt_tokens
    )
    completion_tokens += summary.token_usage.completion_tokens

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return PureAgentRunMetrics(
        case_id=case_id,
        llm_calls=llm_calls,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        local_wall_ms=elapsed_ms,
        risk_level=semantic.risk_level,
    )
