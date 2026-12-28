"""Clause-level contract chunking and deterministic Token budget gating (v0.3)."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

# Bilingual clause heading patterns (Chinese + English contracts)
_CLAUSE_HEADING_RE = re.compile(
    r"(?m)^(?:"
    r"(?:第[一二三四五六七八九十百千万0-9]+[章条节款][^\n]*)"
    r"|(?:Article\s+[0-9IVX]+[^\n]*)"
    r"|(?:Section\s+[0-9]+(?:\.[0-9]+)*[^\n]*)"
    r"|(?:\d+(?:\.\d+)*[\.、]\s+[^\n]+)"
    r")"
)

_HIGH_PRIORITY_RE = re.compile(
    r"(?:payment|fee|price|amount|liability|indemnit|termination|governing\s+law"
    r"|arbitration|jurisdiction|confidential|intellectual\s+property|penalty|breach|override|supersede"
    r"|付款|费用|金额|价款|违约|赔偿|责任上限|无限责任|解除|终止|争议解决|管辖|仲裁|保密|知识产权|补充|变更)",
    re.IGNORECASE,
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")


def estimate_tokens(text: str) -> int:
    """Fast, deterministic token estimator supporting mixed CJK and Latin text."""
    if not text:
        return 0
    cjk_chars = len(_CJK_RE.findall(text))
    other_chars = len(text) - cjk_chars
    # CJK averages ~1.5 chars/token; English/ASCII averages ~4 chars/token.
    return max(1, math.ceil(cjk_chars / 1.5 + other_chars / 4.0))


@dataclass(frozen=True)
class ClauseChunk:
    """Single clause-aligned chunk with positional and content-hash metadata."""

    chunk_id: str
    doc_role: str
    heading: str
    text: str
    char_start: int
    char_end: int
    estimated_tokens: int
    content_sha256: str
    priority: int  # 1 = high-risk commercial/legal clause, 0 = standard clause
    part_index: int = 0
    total_parts: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_role": self.doc_role,
            "heading": self.heading,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "estimated_tokens": self.estimated_tokens,
            "content_sha256": self.content_sha256,
            "priority": self.priority,
            "part_index": self.part_index,
            "total_parts": self.total_parts,
        }


@dataclass(frozen=True)
class ChunkBatch:
    """Token-bounded batch of clause chunks scheduled for one review pass."""

    batch_id: str
    doc_role: str
    chunks: tuple[ClauseChunk, ...]
    estimated_tokens: int


@dataclass(frozen=True)
class BudgetedPlan:
    """Result of applying TokenBudgetGate to a document's clause chunks."""

    doc_role: str
    total_chunks: int
    total_estimated_tokens: int
    selected_batches: tuple[ChunkBatch, ...]
    deferred_chunks: tuple[ClauseChunk, ...]
    budget_degraded: bool
    selected_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_role": self.doc_role,
            "total_chunks": self.total_chunks,
            "total_estimated_tokens": self.total_estimated_tokens,
            "selected_batch_count": len(self.selected_batches),
            "selected_chunk_ids": [
                c.chunk_id for b in self.selected_batches for c in b.chunks
            ],
            "deferred_chunk_ids": [c.chunk_id for c in self.deferred_chunks],
            "budget_degraded": self.budget_degraded,
            "selected_tokens": self.selected_tokens,
        }


class ClauseChunker:
    """Splits long bilingual contracts along clause boundaries with oversize subdivision."""

    def __init__(self, *, max_chunk_tokens: int = 600) -> None:
        if max_chunk_tokens < 40:
            raise ValueError("max_chunk_tokens must be at least 40")
        self.max_chunk_tokens = max_chunk_tokens

    def _split_oversized_clause(
        self,
        *,
        base_id: str,
        doc_role: str,
        heading: str,
        body: str,
        base_start: int,
        priority: int,
    ) -> list[ClauseChunk]:
        # Split on sentence/newline boundaries while keeping heading context.
        sentences = re.split(r"(?<=[。！？.!?\n])\s*", body)
        segments: list[str] = []
        buf: list[str] = []
        buf_tokens = 0
        heading_tokens = estimate_tokens(heading + "\n")
        limit = max(20, self.max_chunk_tokens - heading_tokens)

        for sent in sentences:
            if not sent:
                continue
            s_tokens = estimate_tokens(sent)
            if buf and buf_tokens + s_tokens > limit:
                segments.append("".join(buf))
                buf = [sent]
                buf_tokens = s_tokens
            elif s_tokens > limit:
                # Hard-slice a single gigantic run-on sentence without infinite loop.
                if buf:
                    segments.append("".join(buf))
                    buf = []
                    buf_tokens = 0
                approx_chars = max(40, limit * 2)
                for idx in range(0, len(sent), approx_chars):
                    segments.append(sent[idx : idx + approx_chars])
            else:
                buf.append(sent)
                buf_tokens += s_tokens
        if buf:
            segments.append("".join(buf))

        total_parts = len(segments)
        chunks: list[ClauseChunk] = []
        cursor = base_start
        for part_idx, seg in enumerate(segments):
            part_text = seg if part_idx == 0 else f"[续 {heading}]\n{seg}"
            seg_len = len(seg)
            chunks.append(
                ClauseChunk(
                    chunk_id=f"{base_id}#p{part_idx + 1}",
                    doc_role=doc_role,
                    heading=heading,
                    text=part_text,
                    char_start=cursor,
                    char_end=cursor + seg_len,
                    estimated_tokens=estimate_tokens(part_text),
                    content_sha256=hashlib.sha256(part_text.encode("utf-8")).hexdigest(),
                    priority=priority,
                    part_index=part_idx,
                    total_parts=total_parts,
                )
            )
            cursor += seg_len
        return chunks

    def chunk_document(self, *, doc_role: str, text: str) -> tuple[ClauseChunk, ...]:
        if not text.strip():
            return ()

        matches = list(_CLAUSE_HEADING_RE.finditer(text))
        raw_sections: list[tuple[str, str, int, int]] = []

        if not matches:
            raw_sections.append(("clause_001", "Full Document", 0, len(text)))
        else:
            if matches[0].start() > 0 and text[: matches[0].start()].strip():
                raw_sections.append(("preamble", "Preamble", 0, matches[0].start()))
            for idx, m in enumerate(matches):
                start = m.start()
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
                heading = m.group(0).strip()
                raw_sections.append((f"clause_{idx + 1:03d}", heading, start, end))

        chunks: list[ClauseChunk] = []
        for base_id, heading, start, end in raw_sections:
            section_text = text[start:end].strip()
            if not section_text:
                continue
            priority = 1 if _HIGH_PRIORITY_RE.search(section_text) else 0
            tokens = estimate_tokens(section_text)
            if tokens <= self.max_chunk_tokens:
                chunks.append(
                    ClauseChunk(
                        chunk_id=base_id,
                        doc_role=doc_role,
                        heading=heading,
                        text=section_text,
                        char_start=start,
                        char_end=end,
                        estimated_tokens=tokens,
                        content_sha256=hashlib.sha256(
                            section_text.encode("utf-8")
                        ).hexdigest(),
                        priority=priority,
                    )
                )
            else:
                chunks.extend(
                    self._split_oversized_clause(
                        base_id=base_id,
                        doc_role=doc_role,
                        heading=heading,
                        body=section_text,
                        base_start=start,
                        priority=priority,
                    )
                )

        return tuple(chunks)


class TokenBudgetGate:
    """Packs clause chunks into Token-bounded batches with priority degradation."""

    def __init__(
        self,
        *,
        max_batch_tokens: int = 1200,
        max_total_tokens: int = 4800,
    ) -> None:
        if max_batch_tokens <= 0 or max_total_tokens <= 0:
            raise ValueError("Token budget limits must be positive integers")
        if max_batch_tokens > max_total_tokens:
            raise ValueError("max_batch_tokens cannot exceed max_total_tokens")
        self.max_batch_tokens = max_batch_tokens
        self.max_total_tokens = max_total_tokens

    def plan(self, *, doc_role: str, chunks: Sequence[ClauseChunk]) -> BudgetedPlan:
        total_tokens = sum(c.estimated_tokens for c in chunks)
        if not chunks:
            return BudgetedPlan(
                doc_role=doc_role,
                total_chunks=0,
                total_estimated_tokens=0,
                selected_batches=(),
                deferred_chunks=(),
                budget_degraded=False,
                selected_tokens=0,
            )

        selected_ids: set[str] = set()
        used_tokens = 0
        if total_tokens <= self.max_total_tokens:
            selected_ids = {c.chunk_id for c in chunks}
            used_tokens = total_tokens
            degraded = False
        else:
            degraded = True
            # Priority-first selection: high-risk clauses first, preserving document order within tier.
            ordered = sorted(
                enumerate(chunks),
                key=lambda pair: (-pair[1].priority, pair[0]),
            )
            for _, chunk in ordered:
                if used_tokens + chunk.estimated_tokens <= self.max_total_tokens:
                    selected_ids.add(chunk.chunk_id)
                    used_tokens += chunk.estimated_tokens
                elif not selected_ids:
                    # Always admit at least the single highest-priority chunk so progress never stalls.
                    selected_ids.add(chunk.chunk_id)
                    used_tokens += chunk.estimated_tokens
                    break

        selected = [c for c in chunks if c.chunk_id in selected_ids]
        deferred = tuple(c for c in chunks if c.chunk_id not in selected_ids)

        batches: list[ChunkBatch] = []
        current_batch: list[ClauseChunk] = []
        current_tokens = 0
        for chunk in selected:
            if current_batch and current_tokens + chunk.estimated_tokens > self.max_batch_tokens:
                batches.append(
                    ChunkBatch(
                        batch_id=f"{doc_role}:batch_{len(batches) + 1:03d}",
                        doc_role=doc_role,
                        chunks=tuple(current_batch),
                        estimated_tokens=current_tokens,
                    )
                )
                current_batch = [chunk]
                current_tokens = chunk.estimated_tokens
            else:
                current_batch.append(chunk)
                current_tokens += chunk.estimated_tokens
        if current_batch:
            batches.append(
                ChunkBatch(
                    batch_id=f"{doc_role}:batch_{len(batches) + 1:03d}",
                    doc_role=doc_role,
                    chunks=tuple(current_batch),
                    estimated_tokens=current_tokens,
                )
            )

        return BudgetedPlan(
            doc_role=doc_role,
            total_chunks=len(chunks),
            total_estimated_tokens=total_tokens,
            selected_batches=tuple(batches),
            deferred_chunks=deferred,
            budget_degraded=degraded,
            selected_tokens=used_tokens,
        )
