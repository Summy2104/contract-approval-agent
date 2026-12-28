"""Tests for the sanitized Draftable diff engine, local difflib backend, and report layer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contract_agent.diff import (
    DraftableDiffAdapter,
    ReportError,
    ToolError,
    build_report,
    html_report,
)


class TestDiffAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.docs_dir = self.root / "docs"
        self.out_dir = self.root / "outputs"
        self.docs_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_local_difflib_real_comparison_and_report_artifacts(self) -> None:
        left = self.docs_dir / "baseline.txt"
        right = self.docs_dir / "revised.txt"
        left.write_text(
            "Section 1. Payment within 30 days.\nSection 2. Liability capped at USD 100,000.\n",
            encoding="utf-8",
        )
        right.write_text(
            "Section 1. Payment within 90 days.\nSection 2. Vendor assumes unlimited liability.\n",
            encoding="utf-8",
        )

        adapter = DraftableDiffAdapter(
            allowed_root=self.docs_dir,
            output_root=self.out_dir,
            mode="local",
        )
        result = adapter.compare_documents(left, right)

        self.assertEqual(result.provider, "local_difflib")
        self.assertFalse(result.simulation)
        self.assertEqual(result.business_verdict, "not_evaluated")
        self.assertGreaterEqual(result.counts["text_changes"], 2)
        self.assertGreaterEqual(len(result.hunks), 1)
        self.assertEqual(len(result.raw_sha256), 64)

        # Verify generated HTML / Markdown / JSON report artifacts exist and contain CSP.
        for key in ("report.html", "report.md", "hunks.json"):
            artifact_path = Path(result.artifacts[key])
            self.assertTrue(artifact_path.is_file(), f"Missing artifact {key}")

        html_text = Path(result.artifacts["report.html"]).read_text(encoding="utf-8")
        self.assertIn("Content-Security-Policy", html_text)
        self.assertIn("90", html_text)

        # Expand hunk context via adapter
        hunk_id = result.hunks[0]["id"]
        ctx = adapter.read_hunk_context(
            result.job_id, hunk_id, side="right", scope="paragraph"
        )
        self.assertEqual(ctx["hunk_id"], hunk_id)
        self.assertIn("Payment within 90 days", ctx["text"])

    def test_demo_fixture_explicitly_labeled_simulation(self) -> None:
        left = self.docs_dir / "a.txt"
        right = self.docs_dir / "b.txt"
        left.write_text("identical text", encoding="utf-8")
        right.write_text("identical text", encoding="utf-8")

        adapter = DraftableDiffAdapter(
            allowed_root=self.docs_dir,
            output_root=self.out_dir,
            mode="demo",
        )
        result = adapter.compare_documents(left, right)
        self.assertEqual(result.provider, "demo_fixture")
        self.assertTrue(result.simulation)
        self.assertEqual(result.counts["text_changes"], 1)

    def test_path_traversal_outside_allowed_root_rejected(self) -> None:
        outside = self.root / "secret.txt"
        outside.write_text("do not read", encoding="utf-8")
        inside = self.docs_dir / "ok.txt"
        inside.write_text("ok", encoding="utf-8")

        adapter = DraftableDiffAdapter(
            allowed_root=self.docs_dir,
            output_root=self.out_dir,
            mode="local",
        )
        with self.assertRaises(ToolError) as ctx:
            adapter.compare_documents(outside, inside)
        self.assertEqual(ctx.exception.code, "INVALID_PATH")

    def test_unknown_schema_and_xss_safety(self) -> None:
        job = {
            "job_id": "a" * 32,
            "comparison_id": "a" * 32,
            "provider": "local_difflib",
            "left": {"name": "old.txt", "sha256": "0" * 64},
            "right": {"name": "new.txt", "sha256": "1" * 64},
        }
        # Missing changes array must raise ReportError (never treated as zero diff).
        with self.assertRaises(ReportError):
            build_report({"summary": {}}, job, "2" * 64)

        # Non-whitespace ignore fragment must fail explicitly.
        with self.assertRaises(ReportError):
            build_report(
                {"changes": [{"kind": "ignore", "leftText": "secret clause"}]},
                job,
                "2" * 64,
            )

        # Embedded <script> in contract text must be HTML-escaped.
        raw = {
            "summary": {"anyChanges": True, "changeSummary": {"replacements": 1}},
            "changes": [
                {
                    "kind": "replace",
                    "leftText": "normal",
                    "rightText": "<script>alert('xss')</script>",
                }
            ],
        }
        report = build_report(raw, job, "3" * 64)
        rendered = html_report(report, raw)
        self.assertNotIn("<script>alert", rendered)
        self.assertIn("&lt;script&gt;alert", rendered)


if __name__ == "__main__":
    unittest.main()
