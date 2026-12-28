"""Document diff comparison adapter and Git-diff style report engine."""

from contract_agent.diff.adapter import DraftableDiffAdapter
from contract_agent.diff.diff_report import (
    NOTICE,
    ReportError,
    build_report,
    compact_hunk,
    html_report,
    markdown_report,
    read_context,
)
from contract_agent.diff.draftable_client import (
    Api,
    ConfiguredApi,
    DemoApi,
    LocalTextDiffApi,
    Service,
    ToolError,
)

__all__ = [
    "Api",
    "ConfiguredApi",
    "DemoApi",
    "DraftableDiffAdapter",
    "LocalTextDiffApi",
    "NOTICE",
    "ReportError",
    "Service",
    "ToolError",
    "build_report",
    "compact_hunk",
    "html_report",
    "markdown_report",
    "read_context",
]
