"""
PDF verification for tailored resumes.

This is where the one-page rule stops being a proxy and becomes a fact.
The tailoring agent's character-count limits are a cheap pre-filter that
catches most growth before anything is pushed anywhere; this module reads
the actual compiled PDF and counts actual pages.

Kept separate from the Overleaf automation on purpose: page counting is pure,
deterministic, and testable, while browser automation is neither. Bugs in the
gate itself would be the worst kind, so the gate has no browser in it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

from config.logger import get_logger
from config.settings import get_settings

logger = get_logger(__name__)


class PageLimitExceeded(Exception):
    """Raised when a compiled resume exceeds the configured page limit."""


@dataclass(frozen=True)
class PdfReport:
    path: Path
    pages: int
    limit: int

    @property
    def ok(self) -> bool:
        return self.pages <= self.limit


def count_pages(pdf_path: Path) -> int:
    """Number of pages in a PDF. Raises if the file is missing or unreadable."""
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    if pdf_path.stat().st_size == 0:
        raise ValueError(f"PDF is empty (compile likely failed): {pdf_path}")
    return len(PdfReader(str(pdf_path)).pages)


def check(pdf_path: Path, limit: int | None = None) -> PdfReport:
    """Count pages and compare against the configured limit. Does not raise on failure."""
    limit = limit if limit is not None else get_settings().resume.max_pages
    report = PdfReport(path=pdf_path, pages=count_pages(pdf_path), limit=limit)
    if report.ok:
        logger.info("PDF page check passed: %d page(s), limit %d", report.pages, report.limit)
    else:
        logger.error("PDF page check FAILED: %d page(s), limit %d", report.pages, report.limit)
    return report


def enforce(pdf_path: Path, limit: int | None = None) -> PdfReport:
    """
    Hard gate. Raises PageLimitExceeded if the PDF is over the limit.

    Callers that must not ship an oversized resume should use this rather
    than check(), so the failure cannot be ignored by forgetting to test a
    boolean.
    """
    report = check(pdf_path, limit)
    if not report.ok:
        raise PageLimitExceeded(
            f"{pdf_path.name} compiled to {report.pages} pages, limit is {report.limit}. "
            "Tailoring rejected - the resume must stay within the page limit."
        )
    return report
