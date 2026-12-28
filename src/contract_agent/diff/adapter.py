"""DraftableDiffAdapter implementing DiffEnginePort for the Code-First orchestrator."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from contract_agent.diff.draftable_client import (
    ConfiguredApi,
    DemoApi,
    LocalTextDiffApi,
    Service,
    ToolError,
)
from contract_agent.ports.contracts import DiffComparisonResult


class DraftableDiffAdapter:
    """Adapter unifying local difflib, scripted demo fixture, and live Draftable API."""

    def __init__(
        self,
        *,
        allowed_root: str | Path,
        output_root: str | Path,
        mode: str = "local",
        base_url: str | None = None,
        max_poll_attempts: int = 10,
        poll_interval_seconds: float = 0.0,
    ) -> None:
        if mode not in {"local", "demo", "live"}:
            raise ValueError(f"Unsupported diff mode: {mode} (expected local/demo/live)")
        self.mode = mode
        self.max_poll_attempts = max_poll_attempts
        self.poll_interval_seconds = poll_interval_seconds
        if mode == "local":
            api: Any = LocalTextDiffApi()
        elif mode == "demo":
            api = DemoApi()
        else:
            api = ConfiguredApi(
                base_url
                or os.environ.get("DRAFTABLE_BASE_URL", "https://api.draftable.com/v1")
            )
        self.service = Service(
            api=api,
            allowed_root=Path(allowed_root),
            output_root=Path(output_root),
        )

    def compare_documents(
        self,
        left_path: str | Path,
        right_path: str | Path,
    ) -> DiffComparisonResult:
        submitted = self.service.submit(str(left_path), str(right_path))
        if "error" in submitted:
            err = submitted["error"]
            raise ToolError(err["code"], err["message"])
        job_id = submitted["job_id"]

        polled = submitted
        for _ in range(self.max_poll_attempts):
            polled = self.service.poll(job_id)
            if polled["status"] == "COMPLETED":
                break
            if polled["status"] == "FAILED":
                raise ToolError(
                    "COMPARISON_FAILED",
                    f"Comparison job {job_id} failed; cannot treat as zero differences.",
                )
            if self.poll_interval_seconds > 0:
                time.sleep(self.poll_interval_seconds)

        if polled["status"] != "COMPLETED":
            raise ToolError(
                "POLL_TIMEOUT",
                f"Comparison job {job_id} did not complete within {self.max_poll_attempts} polls.",
            )

        report_meta = self.service.report(job_id)

        # Drain all paginated compact hunks deterministically.
        all_hunks: list[dict[str, Any]] = []
        offset: int | None = 0
        while offset is not None:
            page = self.service.hunks(job_id, offset=offset, limit=20)
            all_hunks.extend(page["hunks"])
            offset = page["next_offset"]

        return DiffComparisonResult(
            job_id=job_id,
            provider=report_meta["provider"],
            simulation=bool(report_meta["simulation"]),
            raw_sha256=report_meta["raw_sha256"],
            counts=report_meta["counts"],
            hunks=tuple(all_hunks),
            warnings=tuple(report_meta["warnings"]),
            artifacts=dict(report_meta["artifacts"]),
            business_verdict=report_meta.get("business_verdict", "not_evaluated"),
        )

    def list_hunks(
        self, job_id: str, *, offset: int = 0, limit: int = 5
    ) -> dict[str, Any]:
        return self.service.hunks(job_id, offset=offset, limit=limit)

    def read_hunk_context(
        self,
        job_id: str,
        hunk_id: str,
        *,
        side: str = "left",
        scope: str = "paragraph",
        offset: int = 0,
        limit: int = 4000,
    ) -> dict[str, Any]:
        return self.service.context(
            job_id,
            hunk_id,
            side=side,
            scope=scope,
            offset=offset,
            limit=limit,
        )
