"""Sanitized, runtime-independent Draftable comparison client (stdlib only).

Supports three pluggable backends sharing the exact same job lifecycle & report layer:
1. ``Api`` / ``ConfiguredApi``: Live Draftable REST API (requires DRAFTABLE_API_TOKEN).
2. ``LocalTextDiffApi``: Deterministic offline text comparison using Python's
   ``difflib.SequenceMatcher`` emitting the Draftable ``change-details`` schema.
3. ``DemoApi``: Scripted fixture (clearly labeled ``simulation=True``).
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import os
import re
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from contract_agent.diff.diff_report import (
    ReportError,
    build_report,
    compact_hunk,
    digest,
    html_report,
    markdown_report,
    read_context,
)

SUPPORTED = {"pdf", "doc", "docx", "docm", "rtf", "txt", "ppt", "pptx", "pptm", "md"}
MAX_FILE = 20 * 1024 * 1024  # 20 MiB local guard
MAX_RESPONSE = 32 * 1024 * 1024


class ToolError(Exception):
    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2))


def atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextlib.contextmanager
def locked(path: Path):
    """Advisory OS file lock released automatically on exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ToolError(
                "BUSY", "Another operation is updating this job. Retry later."
            ) from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward API credentials across redirects.


class Api:
    provider = "draftable"

    def __init__(self, base_url: str, token: str, *, allow_loopback: bool = False):
        parsed = urllib.parse.urlsplit(base_url)
        local_test = (
            allow_loopback
            and parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
        )
        if (
            (parsed.scheme != "https" and not local_test)
            or not parsed.netloc
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise ToolError(
                "CONFIG", "API base URL must be HTTPS (HTTP loopback is test-only)."
            )
        if not token or "\n" in token or "\r" in token:
            raise ToolError(
                "MISSING_CREDENTIALS",
                "Set DRAFTABLE_API_TOKEN locally; never pass it as a tool argument.",
            )
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(
        self,
        method: str,
        route: str,
        fields: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": "Token " + self.token,
            "Accept": "application/json",
        }
        body = None
        if fields is not None:
            boundary = "draftable_" + uuid.uuid4().hex
            parts: list[bytes] = []
            for key, value in fields.items():
                parts.append(
                    (
                        f"--{boundary}\r\n"
                        f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                        f"{value}\r\n"
                    ).encode("utf-8")
                )
            for key, (filename, data) in (files or {}).items():
                parts.append(
                    (
                        f"--{boundary}\r\n"
                        f'Content-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
                        f"Content-Type: application/octet-stream\r\n\r\n"
                    ).encode("ascii")
                    + data
                    + b"\r\n"
                )
            parts.append(f"--{boundary}--\r\n".encode("ascii"))
            body = b"".join(parts)
            headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        req = urllib.request.Request(
            self.base_url + route, body, headers, method=method
        )
        try:
            with self.opener.open(req, timeout=30) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ToolError(
                "HTTP_ERROR", f"Draftable returned HTTP {exc.code}.", exc.code
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ToolError(
                "NETWORK_ERROR",
                "Request did not complete. Keep the job ID and resume; do not blindly resubmit.",
            ) from None
        if len(raw) > MAX_RESPONSE:
            raise ToolError("RESPONSE_TOO_LARGE", "Response exceeds the local 32 MiB guard.")
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ToolError("INVALID_RESPONSE", "Expected a JSON response.") from None
        if not isinstance(value, dict):
            raise ToolError("INVALID_RESPONSE", "Expected a JSON object.")
        return value


class DemoApi:
    """Scripted fixture only. Does NOT compare supplied documents."""

    provider = "demo_fixture"
    base_url = "demo://scripted-fixture-v1"

    def request(
        self,
        method: str,
        route: str,
        fields: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
    ) -> dict[str, Any]:
        del files
        if route.endswith("/change-details"):
            return {
                "simulation": True,
                "summary": {
                    "anyChanges": True,
                    "changeSummary": {"insertions": 0, "deletions": 0, "replacements": 1},
                },
                "changes": [
                    {"kind": "match", "text": "Payment within "},
                    {"kind": "replace", "leftText": "30", "rightText": "60"},
                    {"kind": "match", "text": " days."},
                ],
            }
        identifier = (
            fields["identifier"]
            if method == "POST" and fields is not None
            else route.rsplit("/", 1)[-1]
        )
        return {
            "identifier": identifier,
            "ready": method == "GET",
            "failed": False,
            "public": False,
        }


class LocalTextDiffApi:
    """Deterministic offline text comparison engine emitting Draftable change-details JSON.

    Unlike ``DemoApi``, this backend actually compares the submitted UTF-8 text documents
    token-by-token using ``difflib.SequenceMatcher`` so local orchestrator runs and v0.4
    Golden Set evaluations produce genuine diffs and Git-style reports with zero network I/O.
    """

    provider = "local_difflib"
    base_url = "local://difflib-v1"
    _TOKEN_RE = re.compile(r"\s+|[^\s\w]|[\w]+", re.UNICODE)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, tuple[str, str]] = {}

    def _tokenize(self, text: str) -> list[str]:
        return self._TOKEN_RE.findall(text)

    def _diff_texts(self, left_text: str, right_text: str) -> dict[str, Any]:
        left_tokens = self._tokenize(left_text)
        right_tokens = self._tokenize(right_text)
        matcher = difflib.SequenceMatcher(a=left_tokens, b=right_tokens, autojunk=False)
        changes: list[dict[str, Any]] = []
        counts = {"matches": 0, "insertions": 0, "deletions": 0, "replacements": 0}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            left_chunk = "".join(left_tokens[i1:i2])
            right_chunk = "".join(right_tokens[j1:j2])
            if tag == "equal":
                if left_chunk:
                    changes.append(
                        {
                            "kind": "match",
                            "text": left_chunk,
                            "leftRegion": {"pageIndex": 0},
                            "rightRegion": {"pageIndex": 0},
                        }
                    )
                    counts["matches"] += 1
            elif tag == "replace":
                changes.append(
                    {
                        "kind": "replace",
                        "leftText": left_chunk,
                        "rightText": right_chunk,
                        "leftRegion": {"pageIndex": 0},
                        "rightRegion": {"pageIndex": 0},
                    }
                )
                counts["replacements"] += 1
            elif tag == "delete":
                changes.append(
                    {
                        "kind": "delete",
                        "leftText": left_chunk,
                        "leftRegion": {"pageIndex": 0},
                    }
                )
                counts["deletions"] += 1
            elif tag == "insert":
                changes.append(
                    {
                        "kind": "insert",
                        "rightText": right_chunk,
                        "rightRegion": {"pageIndex": 0},
                    }
                )
                counts["insertions"] += 1
        any_changes = (
            counts["insertions"] + counts["deletions"] + counts["replacements"]
        ) > 0
        return {
            "simulation": False,
            "summary": {"anyChanges": any_changes, "changeSummary": counts},
            "changes": changes,
        }

    def request(
        self,
        method: str,
        route: str,
        fields: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
    ) -> dict[str, Any]:
        if method == "POST" and route == "/comparisons":
            assert fields is not None and files is not None
            identifier = fields["identifier"]
            left_bytes = files["left.file"][1]
            right_bytes = files["right.file"][1]
            left_text = left_bytes.decode("utf-8", errors="replace")
            right_text = right_bytes.decode("utf-8", errors="replace")
            with self._lock:
                self._jobs[identifier] = (left_text, right_text)
            return {
                "identifier": identifier,
                "ready": False,
                "failed": False,
                "public": False,
            }
        if route.endswith("/change-details"):
            identifier = route.split("/")[2]
            with self._lock:
                if identifier not in self._jobs:
                    raise ToolError("JOB_NOT_FOUND", "Unknown local diff job identifier.")
                left_text, right_text = self._jobs[identifier]
            return self._diff_texts(left_text, right_text)
        identifier = route.rsplit("/", 1)[-1]
        with self._lock:
            if identifier not in self._jobs:
                raise ToolError("JOB_NOT_FOUND", "Unknown local diff job identifier.")
        return {
            "identifier": identifier,
            "ready": True,
            "failed": False,
            "public": False,
        }


class ConfiguredApi:
    """Credentials are required on network requests, not on saved-evidence reads."""

    provider = "draftable"

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return Api(
            self.base_url, os.environ.get("DRAFTABLE_API_TOKEN", "")
        ).request(*args, **kwargs)


class Service:
    def __init__(self, api: Any, allowed_root: Path, output_root: Path):
        self.api = api
        self.allowed_root = allowed_root.resolve()
        self.output_root = output_root.resolve()

    def _input(self, value: str) -> tuple[dict[str, Any], bytes]:
        path = Path(value)
        path = (
            (self.allowed_root / path).resolve()
            if not path.is_absolute()
            else path.resolve()
        )
        if not path.is_relative_to(self.allowed_root) or not path.is_file():
            raise ToolError(
                "INVALID_PATH", "Input must be a file inside allowed_root."
            )
        extension = path.suffix.lower().lstrip(".")
        if extension not in SUPPORTED:
            raise ToolError("UNSUPPORTED_TYPE", "Unsupported input extension.")
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE + 1)
        if not data or len(data) > MAX_FILE:
            raise ToolError(
                "INVALID_SIZE", "Input must contain 1 byte to 20 MiB (local guard)."
            )
        return (
            {
                "path": str(path),
                "file_type": extension,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
                "name": path.name,
            },
            data,
        )

    def _directory(self, job_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise ToolError(
                "INVALID_JOB_ID", "Expected a local 32-character hexadecimal job ID."
            )
        return self.output_root / job_id

    def _load(self, job_id: str) -> dict[str, Any]:
        try:
            result = json.loads(
                (self._directory(job_id) / "job.json").read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            raise ToolError("JOB_NOT_FOUND", "No local job record for this ID.") from None
        if (
            result["api_base_url"] != self.api.base_url
            or result["provider"] != self.api.provider
        ):
            raise ToolError(
                "PROVIDER_MISMATCH",
                "Use the same provider and API endpoint that created this job.",
            )
        return result

    def _view(self, job: dict[str, Any]) -> dict[str, Any]:
        directory = self._directory(job["job_id"])
        result: dict[str, Any] = {
            "job_id": job["job_id"],
            "comparison_id": job["comparison_id"],
            "provider": job["provider"],
            "simulation": job["provider"] == "demo_fixture",
            "status": job["status"],
            "manifest_path": str(directory / "job.json"),
            "business_verdict": "not_evaluated",
        }
        if job["status"] == "COMPLETED":
            result["details_path"] = str(directory / "change-details.json")
            result["next_action"] = (
                "Use report, then hunks and context. Approval requires business review."
            )
        elif job["status"] == "FAILED":
            result["next_action"] = (
                "Comparison failed; do not interpret it as no differences."
            )
        else:
            result["next_action"] = "Call poll with this job_id."
        return result

    def submit(self, left_path: str, right_path: str) -> dict[str, Any]:
        left, left_bytes = self._input(left_path)
        right, right_bytes = self._input(right_path)
        job_id = uuid.uuid4().hex
        directory = self._directory(job_id)
        job: dict[str, Any] = {
            "schema_version": 1,
            "job_id": job_id,
            "comparison_id": job_id,
            "provider": self.api.provider,
            "api_base_url": self.api.base_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "SUBMITTING",
            "left": left,
            "right": right,
        }
        atomic_json(directory / "job.json", job)
        with locked(directory / ".lock"):
            try:
                reply = self.api.request(
                    "POST",
                    "/comparisons",
                    {
                        "identifier": job_id,
                        "public": "false",
                        "expiry_time": (
                            datetime.now(timezone.utc) + timedelta(days=1)
                        ).isoformat(),
                        "left.file_type": left["file_type"],
                        "right.file_type": right["file_type"],
                        "left.display_name": left["name"],
                        "right.display_name": right["name"],
                    },
                    {
                        "left.file": ("left." + left["file_type"], left_bytes),
                        "right.file": ("right." + right["file_type"], right_bytes),
                    },
                )
                if reply.get("identifier") != job_id:
                    raise ToolError(
                        "INVALID_RESPONSE",
                        "Unexpected comparison identifier; inspect the saved job.",
                    )
                job["status"] = "SUBMITTED"
                atomic_json(directory / "job.json", job)
            except ToolError as exc:
                job["status"] = "SUBMISSION_UNKNOWN"
                job["last_error"] = exc.code
                atomic_json(directory / "job.json", job)
                return {
                    **self._view(job),
                    "error": {"code": exc.code, "message": str(exc)},
                }
        return self._view(job)

    def poll(self, job_id: str) -> dict[str, Any]:
        directory = self._directory(job_id)
        with locked(directory / ".lock"):
            job = self._load(job_id)
            if job["status"] in {"COMPLETED", "FAILED"}:
                return self._view(job)
            response = self.api.request("GET", "/comparisons/" + job["comparison_id"])
            if (
                response.get("identifier") != job["comparison_id"]
                or type(response.get("ready")) is not bool
            ):
                raise ToolError(
                    "INVALID_RESPONSE", "Missing or invalid comparison status fields."
                )
            atomic_json(directory / "comparison-status.json", response)
            if not response["ready"]:
                job["status"] = "PROCESSING"
            elif type(response.get("failed")) is not bool:
                raise ToolError(
                    "INVALID_RESPONSE",
                    "Ready comparison must include a boolean failed field.",
                )
            elif response["failed"]:
                job["status"] = "FAILED"
            else:
                details = self.api.request(
                    "GET", "/comparisons/" + job["comparison_id"] + "/change-details"
                )
                atomic_json(directory / "change-details.json", details)
                job["status"] = "COMPLETED"
            atomic_json(directory / "job.json", job)
            return self._view(job)

    def _report_data(self, job_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        job = self._load(job_id)
        if job["status"] != "COMPLETED":
            raise ToolError(
                "NOT_READY", "A completed job with saved change-details is required."
            )
        directory = self._directory(job_id)
        data = (directory / "change-details.json").read_bytes()
        raw = json.loads(data)
        try:
            report = build_report(raw, job, digest(data))
        except ReportError as exc:
            raise ToolError("UNSUPPORTED_REPORT_SCHEMA", str(exc)) from exc
        return job, raw, report

    def report(self, job_id: str) -> dict[str, Any]:
        directory = self._directory(job_id)
        with locked(directory / ".lock"):
            job, raw, report = self._report_data(job_id)
            target = directory / (
                f"report-v{report['schema_version']}-" + report["raw_sha256"]
            )
            atomic_json(target / "hunks.json", report)
            atomic_text(target / "report.md", markdown_report(report))
            atomic_text(target / "report.html", html_report(report, raw))
        return {
            **self._view(job),
            "counts": report["counts"],
            "coverage": report["coverage"],
            "warnings": report["warnings"],
            "raw_sha256": report["raw_sha256"],
            "artifacts": {
                name: str(target / name)
                for name in ("report.html", "report.md", "hunks.json")
            },
        }

    def hunks(self, job_id: str, offset: int = 0, limit: int = 5) -> dict[str, Any]:
        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 20
        ):
            raise ToolError("INVALID_PAGE", "offset >= 0; limit must be 1..20.")
        job, _, report = self._report_data(job_id)
        if offset > len(report["hunks"]):
            raise ToolError("INVALID_PAGE", "offset exceeds hunk count.")
        page_items: list[dict[str, Any]] = []
        size = 0
        for hunk in report["hunks"][offset : offset + limit]:
            item = compact_hunk(hunk)
            length = len(json.dumps(item, ensure_ascii=False))
            if page_items and size + length > 24000:
                break
            page_items.append(item)
            size += length
        stop = offset + len(page_items)
        return {
            **self._view(job),
            "counts": report["counts"],
            "raw_sha256": report["raw_sha256"],
            "offset": offset,
            "hunks": page_items,
            "next_offset": stop if stop < len(report["hunks"]) else None,
            "warnings": report["warnings"],
            "context_source": report["context_source"],
            "content_notice": report["content_notice"],
        }

    def context(
        self,
        job_id: str,
        hunk_id: str,
        side: str = "left",
        scope: str = "paragraph",
        offset: int = 0,
        limit: int = 4000,
    ) -> dict[str, Any]:
        job, raw, report = self._report_data(job_id)
        try:
            result = read_context(raw, report, hunk_id, side, scope, offset, limit)
        except ReportError as exc:
            raise ToolError("INVALID_CONTEXT", str(exc)) from exc
        return {**self._view(job), "raw_sha256": report["raw_sha256"], **result}
