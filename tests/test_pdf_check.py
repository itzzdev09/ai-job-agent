"""
Tests for the one-page gate.

Real PDFs are generated here rather than mocked — the whole point of this
module is that it reads an actual compiled artifact, so a mocked page count
would test nothing.
"""

import pytest
from pypdf import PdfWriter

from agents.pdf_check import PageLimitExceeded, check, count_pages, enforce


def make_pdf(path, pages: int):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)  # US Letter
    with open(path, "wb") as f:
        writer.write(f)
    return path


def test_counts_single_page(tmp_path):
    assert count_pages(make_pdf(tmp_path / "one.pdf", 1)) == 1


def test_counts_multiple_pages(tmp_path):
    assert count_pages(make_pdf(tmp_path / "three.pdf", 3)) == 3


def test_missing_pdf_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        count_pages(tmp_path / "nope.pdf")


def test_empty_pdf_raises(tmp_path):
    """A zero-byte file means the compile failed — that must not read as 0 pages."""
    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="compile likely failed"):
        count_pages(empty)


def test_check_passes_at_limit(tmp_path):
    report = check(make_pdf(tmp_path / "one.pdf", 1), limit=1)
    assert report.ok
    assert report.pages == 1


def test_check_fails_over_limit(tmp_path):
    report = check(make_pdf(tmp_path / "two.pdf", 2), limit=1)
    assert not report.ok
    assert report.pages == 2


def test_enforce_raises_on_two_pages(tmp_path):
    """The hard gate: a 2-page resume must never be shippable."""
    with pytest.raises(PageLimitExceeded, match="compiled to 2 pages"):
        enforce(make_pdf(tmp_path / "two.pdf", 2), limit=1)


def test_enforce_returns_report_when_within_limit(tmp_path):
    report = enforce(make_pdf(tmp_path / "one.pdf", 1), limit=1)
    assert report.ok and report.pages == 1


def test_enforce_uses_configured_limit_by_default(tmp_path):
    """max_pages: 1 in config is the default — no caller needs to remember it."""
    with pytest.raises(PageLimitExceeded):
        enforce(make_pdf(tmp_path / "two.pdf", 2))
