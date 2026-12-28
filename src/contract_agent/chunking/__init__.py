"""Clause-level chunking, Token budget gate, SQLite task checkpoints, cross-doc checking, and OCR fallback."""

from contract_agent.chunking.checkpoint import (
    CheckpointRecord,
    IsolatedDocumentContext,
    TaskCheckpointStore,
)
from contract_agent.chunking.clause_chunker import (
    BudgetedPlan,
    ChunkBatch,
    ClauseChunk,
    ClauseChunker,
    TokenBudgetGate,
    estimate_tokens,
)
from contract_agent.chunking.cross_doc import (
    CrossDocAuditResult,
    CrossDocConflict,
    CrossDocumentChecker,
    ExtractedContractTerms,
    extract_contract_terms,
)
from contract_agent.chunking.ocr import (
    DocumentTextExtractor,
    MockOCRProvider,
    OCRProviderPort,
    OCRResult,
    TextExtractionReport,
)

__all__ = [
    "BudgetedPlan",
    "CheckpointRecord",
    "ChunkBatch",
    "ClauseChunk",
    "ClauseChunker",
    "CrossDocAuditResult",
    "CrossDocConflict",
    "CrossDocumentChecker",
    "DocumentTextExtractor",
    "ExtractedContractTerms",
    "IsolatedDocumentContext",
    "MockOCRProvider",
    "OCRProviderPort",
    "OCRResult",
    "TaskCheckpointStore",
    "TextExtractionReport",
    "TokenBudgetGate",
    "estimate_tokens",
    "extract_contract_terms",
]
