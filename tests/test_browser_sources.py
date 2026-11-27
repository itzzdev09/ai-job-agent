"""
Tests for the browser-driven job sources: card parsing, URL building, blocking.

The browser itself is never started here. Card text is fed in as the raw lines
Playwright would return, which is the whole point of keeping interpretation in
pure functions - board markup changes constantly, and these are the tests that
tell you which half broke.
"""

import dataclasses

import pytest

from agents.job_sources.browser_base import (
    RawCard,
    clean_lines,
    is_blocked_page,
    layout_warning,
    looks_like_location,
    parse_card,
    remote_type_of,
    to_posting,
)
from agents.job_sources.linkedin import LinkedInSource
from agents.job_sources.naukri import NaukriSource, job_id_from_url, slugify_for_url
from agents.search_agent import build_sources
from config.settings import get_settings


# ---------- card text cleaning ----------

def test_clean_lines_drops_badges_and_repeats():
    lines = ["Data Analyst", "Data Analyst", "Acme Corp", "Promoted", "Easy Apply", "", "  "]
    assert clean_lines(lines) == ["Data Analyst", "Acme Corp"]


def test_clean_lines_drops_applicant_and_posted_noise():
    lines = ["QA Engineer", "Acme", "3 days ago", "12 applicants", "Hyderabad, India"]
    assert clean_lines(lines) == ["QA Engineer", "Acme", "Hyderabad, India"]


@pytest.mark.parametrize(
    "line,expected",
    [
        ("Hyderabad, Telangana, India", True),
        ("Bengaluru", True),
        ("Remote", True),
        ("Acme Technologies Pvt Ltd", False),
        ("Data Analyst", False),
    ],
)
def test_looks_like_location(line, expected):
    assert looks_like_location(line) is expected


# ---------- the real shapes these boards emit ----------

def test_parses_a_linkedin_card():
    card = RawCard(
        external_id="4012345678",
        url="https://www.linkedin.com/jobs/view/4012345678/",
        title="Data Analyst",
        lines=["Data Analyst", "Data Analyst", "Acme Corp", "Hyderabad, Telangana, India",
               "Promoted", "Easy Apply"],
    )
    assert parse_card(card) == ("Acme Corp", "Hyderabad, Telangana, India")


def test_parses_a_naukri_card_with_an_experience_line():
    card = RawCard(
        external_id="280725012345",
        url="https://www.naukri.com/job-listings-data-analyst-acme-hyderabad-280725012345",
        title="Data Analyst",
        lines=["Data Analyst", "Acme Solutions", "0-2 Yrs", "Not disclosed", "Hyderabad"],
    )
    company, location = parse_card(card)
    assert company == "Acme Solutions"
    assert location == "Hyderabad"


def test_experience_line_is_never_mistaken_for_a_company():
    card = RawCard(
        external_id="1", url="https://example.com/1", title="QA Engineer",
        lines=["QA Engineer", "0-2 Yrs", "Globex Ltd", "Pune"],
    )
    company, _ = parse_card(card)
    assert company == "Globex Ltd"


@pytest.mark.parametrize(
    "location,card_text,expected",
    [
        ("Hyderabad", "Hybrid", "hybrid"),
        ("Remote", "", "remote"),
        ("Bangalore", "On-site", "onsite"),
        ("", "", ""),
    ],
)
def test_remote_type_of(location, card_text, expected):
    assert remote_type_of(location, card_text) == expected


def test_to_posting_skips_a_card_it_could_not_parse():
    card = RawCard(external_id="1", url="https://example.com/1", title="", lines=[])
    assert to_posting(card, "linkedin") is None


def test_to_posting_builds_a_normal_posting():
    card = RawCard(
        external_id="4012345678",
        url="https://www.linkedin.com/jobs/view/4012345678/",
        title="Data Analyst",
        lines=["Data Analyst", "Acme Corp", "Remote"],
    )
    posting = to_posting(card, "linkedin")
    assert posting.source == "linkedin"
    assert posting.external_id == "4012345678"
    assert posting.company == "Acme Corp"
    assert posting.remote_type == "remote"


# ---------- bot checks ----------

@pytest.mark.parametrize(
    "text",
    ["Please verify you are a human", "We've detected unusual activity", "Security check"],
)
def test_is_blocked_page_detects_bot_checks(text):
    assert is_blocked_page(f"<html><body>{text}</body></html>") is True


def test_is_blocked_page_passes_a_normal_results_page():
    assert is_blocked_page("<html><body>142 results for Data Analyst</body></html>") is False


# ---------- URL building ----------

def test_linkedin_search_url_filters_to_entry_level():
    url = LinkedInSource(["data analyst"], ["Hyderabad"]).search_url("data analyst", "Hyderabad")
    assert "keywords=data+analyst" in url
    assert "location=Hyderabad" in url
    assert "f_E=1%2C2" in url  # internship + entry level


def test_naukri_search_url_uses_the_fresher_filter():
    url = NaukriSource(["data analyst"], ["Hyderabad"]).search_url("data analyst", "Hyderabad")
    assert url == "https://www.naukri.com/data-analyst-jobs-in-hyderabad?experience=0"


@pytest.mark.parametrize(
    "value,expected",
    [("Data Analyst", "data-analyst"), ("MIS Executive", "mis-executive"), ("Remote", "remote")],
)
def test_slugify_for_url(value, expected):
    assert slugify_for_url(value) == expected


def test_job_id_from_url_reads_naukris_trailing_id():
    url = "https://www.naukri.com/job-listings-data-analyst-acme-hyderabad-280725012345"
    assert job_id_from_url(url) == "280725012345"


def test_job_id_falls_back_to_the_slug_if_the_scheme_changes():
    url = "https://www.naukri.com/job-listings-some-new-format"
    assert job_id_from_url(url) == "job-listings-some-new-format"


# ---------- wiring into the search agent ----------

def test_browser_sources_are_built_when_enabled():
    # Only `naukri` is in the sources list right now (`linkedin` runs via the
    # Apify actor instead) - so that's the one browser source that must build.
    names = {source.name for source in build_sources(get_settings())}
    assert "naukri" in names


def test_no_browser_run_keeps_the_api_boards_only():
    sources = build_sources(get_settings(), use_browser=False)
    names = {source.name for source in sources}
    assert "linkedin" not in names and "naukri" not in names
    assert "greenhouse" in names  # the API boards still run


def test_browser_sources_are_skipped_when_no_queries_are_configured():
    settings = get_settings()
    scoped = dataclasses.replace(
        settings,
        job_search=dataclasses.replace(
            settings.job_search,
            browser_search=dataclasses.replace(settings.job_search.browser_search, roles=[]),
        ),
    )
    names = {source.name for source in build_sources(scoped)}
    assert "linkedin" not in names


class TestBlockDetectionFalsePositive:
    """
    Naukri and LinkedIn embed a hidden zero-size reCAPTCHA iframe on every
    page. Matching markers against raw HTML flagged every healthy results page
    as blocked, which reduced both sources to zero postings for weeks while
    looking exactly like a genuine block.
    """

    HIDDEN_IFRAME = (
        '<iframe src="https://www.google.com/recaptcha/api2/aframe" '
        'width="0" height="0" style="display: none;"></iframe>'
    )

    def test_hidden_recaptcha_iframe_is_not_a_block(self):
        from agents.job_sources.browser_base import is_blocked_page

        visible_text = "Data Analyst Jobs In Hyderabad\n767 vacancies\nFilters"
        assert not is_blocked_page(visible_text)

    def test_raw_html_would_have_false_positived(self):
        """Documents the bug: the marker really is present in the HTML."""
        from agents.job_sources.browser_base import is_blocked_page

        assert is_blocked_page(self.HIDDEN_IFRAME)

    def test_real_challenge_text_is_still_detected(self):
        from agents.job_sources.browser_base import is_blocked_page

        assert is_blocked_page("Please verify you are a human to continue")
        assert is_blocked_page("We've detected unusual activity from your account")


class TestKeptTabCap:
    """
    keep_open was added so filled forms survive, but without a cap it left
    sixty-odd CDP targets behind over one session and connect_over_cdp began
    timing out at 90s - the window became unusable for every later run.
    """

    class FakePage:
        def __init__(self, name):
            self.name = name
            self.closed = False

        def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self, count):
            self.pages = [TestKeptTabCap.FakePage(f"p{i}") for i in range(count)]

    def test_closes_oldest_when_over_the_cap(self):
        from browser.page_session import _trim_kept_tabs

        context = self.FakeContext(12)
        _trim_kept_tabs(context, keep=8)
        closed = [p.name for p in context.pages if p.closed]
        assert len(closed) == 4
        assert "p0" not in closed, "the window's own first tab must survive"
        assert closed == ["p1", "p2", "p3", "p4"], "oldest first, newest preserved"

    def test_does_nothing_under_the_cap(self):
        from browser.page_session import _trim_kept_tabs

        context = self.FakeContext(5)
        _trim_kept_tabs(context, keep=8)
        assert not any(p.closed for p in context.pages)

    def test_survives_a_context_that_raises(self):
        from browser.page_session import _trim_kept_tabs

        class Broken:
            @property
            def pages(self):
                raise RuntimeError("gone")

        _trim_kept_tabs(Broken(), keep=8)  # must not raise


# ---------- layout drift ----------

@pytest.mark.parametrize(
    "searches, cards, postings, expected",
    [
        (4, 0, 0, "no job cards"),
        (4, 30, 0, "could not read"),
        (4, 30, 12, ""),
        (0, 0, 0, ""),
    ],
)
def test_layout_warning(searches, cards, postings, expected):
    message = layout_warning(searches, cards, postings)
    assert expected in message if expected else message == ""
