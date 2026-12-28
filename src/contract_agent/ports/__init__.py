"""External system port protocols and pluggable mock adapters."""

from contract_agent.ports.contracts import (
    ApprovalSummary,
    ArchivePort,
    ArchiveReceipt,
    ClauseFinding,
    ContractSystemPort,
    DiffComparisonResult,
    DiffEnginePort,
    ESignEnvelope,
    ESignPort,
    ExternalContractRecord,
    IntentResult,
    LLMProviderPort,
    SemanticReviewResult,
    TokenUsage,
)
from contract_agent.ports.mocks import (
    DeterministicMockLLMProvider,
    ExternalAdapterError,
    MockArchiveAdapter,
    MockContractSystemAdapter,
    MockESignAdapter,
    OpenAICompatibleLLMProvider,
)

__all__ = [
    "ApprovalSummary",
    "ArchivePort",
    "ArchiveReceipt",
    "ClauseFinding",
    "ContractSystemPort",
    "DeterministicMockLLMProvider",
    "DiffComparisonResult",
    "DiffEnginePort",
    "ESignEnvelope",
    "ESignPort",
    "ExternalAdapterError",
    "ExternalContractRecord",
    "IntentResult",
    "LLMProviderPort",
    "MockArchiveAdapter",
    "MockContractSystemAdapter",
    "MockESignAdapter",
    "OpenAICompatibleLLMProvider",
    "SemanticReviewResult",
    "TokenUsage",
]
