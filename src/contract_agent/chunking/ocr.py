"""Pluggable OCR fallback interface for scanned PDFs and image contracts (v0.3).

Design invariant:
An unreadable or scanned document is NEVER silently treated as empty or "no risk".
When binary/scanned content or abnormally low text density is detected, the extractor
automatically delegates to a pluggable ``OCRProviderPort``; if OCR is absent, fails,
or returns low confidence, explicit high/medium warnings are propagated to human review.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

_BINARY_SIGNATURES = (
    b"%PDF-",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",  # JPEG
    b"II*\x00",  # TIFF little-endian
    b"MM\x00*",  # TIFF big-endian
)
_SCANNED_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"})
_PRINTABLE_WORD_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


@dataclass(frozen=True)
class OCRResult:
    """Output from a pluggable OCR engine."""

    text: str
    confidence: float  # 0.0 .. 1.0
    page_count: int
    low_confidence_pages: tuple[int, ...] = ()
    provider_name: str = "mock-ocr"
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class TextExtractionReport:
    """Outcome of extracting text from a document, including OCR fallback telemetry."""

    filename: str
    sha256: str
    text: str
    status: str  # "TEXT_EXTRACTED" | "OCR_FALLBACK_OK" | "OCR_LOW_CONFIDENCE" | "OCR_REQUIRED_UNRESOLVED"
    used_ocr: bool
    ocr_confidence: float | None = None
    low_confidence_pages: tuple[int, ...] = ()
    ocr_provider: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "sha256": self.sha256,
            "char_count": len(self.text),
            "status": self.status,
            "used_ocr": self.used_ocr,
            "ocr_confidence": self.ocr_confidence,
            "low_confidence_pages": list(self.low_confidence_pages),
            "ocr_provider": self.ocr_provider,
            "warnings": list(self.warnings),
        }


@runtime_checkable
class OCRProviderPort(Protocol):
    """Pluggable OCR interface (e.g., PaddleOCR, Tesseract, Cloud Vision, or Mock)."""

    def extract_text(self, *, filename: str, raw_bytes: bytes) -> OCRResult: ...


class MockOCRProvider:
    """Deterministic local OCR adapter for tests and v0.4 Golden Set scanned cases."""

    def __init__(
        self,
        *,
        provider_name: str = "mock-ocr-v1",
        default_confidence: float = 0.94,
        fail_on_unknown: bool = False,
    ) -> None:
        self.provider_name = provider_name
        self.default_confidence = default_confidence
        self.fail_on_unknown = fail_on_unknown
        self._by_sha256: dict[str, OCRResult] = {}
        self._by_filename: dict[str, OCRResult] = {}
        self.call_count = 0

    def register_result(
        self,
        *,
        result: OCRResult,
        raw_bytes: bytes | None = None,
        filename: str | None = None,
    ) -> None:
        if raw_bytes is not None:
            self._by_sha256[hashlib.sha256(raw_bytes).hexdigest()] = result
        if filename is not None:
            self._by_filename[filename] = result

    def extract_text(self, *, filename: str, raw_bytes: bytes) -> OCRResult:
        self.call_count += 1
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if digest in self._by_sha256:
            return self._by_sha256[digest]
        if filename in self._by_filename:
            return self._by_filename[filename]
        if self.fail_on_unknown:
            raise RuntimeError(f"MockOCRProvider has no registered text for {filename}")
        # Fallback for synthetic PDFs carrying embedded UTF-8 marker text after %PDF- header
        marker = b"OCR_TEXT:"
        if marker in raw_bytes:
            extracted = raw_bytes.split(marker, 1)[1].decode("utf-8", errors="replace").strip()
            return OCRResult(
                text=extracted,
                confidence=self.default_confidence,
                page_count=1,
                provider_name=self.provider_name,
            )
        return OCRResult(
            text="",
            confidence=0.0,
            page_count=1,
            low_confidence_pages=(1,),
            provider_name=self.provider_name,
            warnings=("MockOCRProvider could not recognize text from scanned binary.",),
        )


class DocumentTextExtractor:
    """Detects scanned/low-density documents and routes them through OCRProviderPort."""

    def __init__(
        self,
        *,
        ocr_provider: OCRProviderPort | None = None,
        min_confidence: float = 0.75,
        min_readable_chars: int = 12,
    ) -> None:
        self.ocr_provider = ocr_provider
        self.min_confidence = min_confidence
        self.min_readable_chars = min_readable_chars

    @staticmethod
    def _looks_scanned_or_binary(filename: str, raw_bytes: bytes) -> bool:
        lower = filename.lower()
        if any(raw_bytes.startswith(sig) for sig in _BINARY_SIGNATURES):
            return True
        if any(lower.endswith(ext) for ext in _SCANNED_EXTENSIONS):
            return True
        if b"\x00" in raw_bytes[:2048]:
            return True
        return False

    def extract(self, *, filename: str, raw_bytes: bytes) -> TextExtractionReport:
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        needs_ocr = self._looks_scanned_or_binary(filename, raw_bytes)

        if not needs_ocr:
            decoded = raw_bytes.decode("utf-8", errors="replace")
            readable_chars = sum(len(m.group(0)) for m in _PRINTABLE_WORD_RE.finditer(decoded))
            if readable_chars >= self.min_readable_chars:
                return TextExtractionReport(
                    filename=filename,
                    sha256=sha256,
                    text=decoded,
                    status="TEXT_EXTRACTED",
                    used_ocr=False,
                )
            needs_ocr = True

        # Scanned or low-density document -> route to pluggable OCR fallback
        if self.ocr_provider is None:
            return TextExtractionReport(
                filename=filename,
                sha256=sha256,
                text="",
                status="OCR_REQUIRED_UNRESOLVED",
                used_ocr=False,
                warnings=(
                    f"Document '{filename}' appears to be a scanned/image file or lacks a "
                    "readable text layer, and no OCRProviderPort is configured. Manual visual review required.",
                ),
            )

        try:
            ocr_res = self.ocr_provider.extract_text(filename=filename, raw_bytes=raw_bytes)
        except Exception as exc:  # noqa: BLE001 - explicit degraded error boundary
            return TextExtractionReport(
                filename=filename,
                sha256=sha256,
                text="",
                status="OCR_REQUIRED_UNRESOLVED",
                used_ocr=True,
                warnings=(f"OCR provider failed for '{filename}': {exc}",),
            )

        warnings = list(ocr_res.warnings)
        if not ocr_res.text.strip():
            warnings.append(
                f"OCR returned empty text for '{filename}'; cannot treat as clean contract."
            )
            return TextExtractionReport(
                filename=filename,
                sha256=sha256,
                text="",
                status="OCR_REQUIRED_UNRESOLVED",
                used_ocr=True,
                ocr_confidence=ocr_res.confidence,
                low_confidence_pages=ocr_res.low_confidence_pages,
                ocr_provider=ocr_res.provider_name,
                warnings=tuple(warnings),
            )

        low_conf = ocr_res.confidence < self.min_confidence or bool(
            ocr_res.low_confidence_pages
        )
        if low_conf:
            warnings.append(
                f"OCR confidence ({ocr_res.confidence:.2f}) below threshold ({self.min_confidence:.2f}) "
                f"or low-confidence pages {list(ocr_res.low_confidence_pages)} detected; verify scan visually."
            )
        return TextExtractionReport(
            filename=filename,
            sha256=sha256,
            text=ocr_res.text,
            status="OCR_LOW_CONFIDENCE" if low_conf else "OCR_FALLBACK_OK",
            used_ocr=True,
            ocr_confidence=ocr_res.confidence,
            low_confidence_pages=ocr_res.low_confidence_pages,
            ocr_provider=ocr_res.provider_name,
            warnings=tuple(warnings),
        )
