"""
Tests for the Apify-hosted LinkedIn/Naukri connectors.

No real HTTP happens here - `requests.Session.post` is monkeypatched with a
fake that returns recorded-shape dataset items, the same approach the other
connector tests use for the boards' own APIs. What's under test is the
mapping from each Actor's output shape to JobPosting, and that a missing
token or a failed run degrades to an empty list rather than raising - a dead
Actor must not cost the run every other source found.
"""

from __future__ import annotations

import pytest
import requests

from agents.job_sources.apify_source import ApifyLinkedInSource, ApifyNaukriSource


class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def json(self):
        return self._payload


class FakeSession(requests.Session):
    """Records every POST and returns whatever payload was queued for it."""

    def __init__(self, payload):
        super().__init__()
        self.payload = payload
        self.calls: list[dict] = []

    def post(self, url, params=None, json=None, timeout=None):
        self.calls.append({"url": url, "params": params, "json": json})
        return FakeResponse(self.payload)


# ---------- LinkedIn mapping ----------

LINKEDIN_ITEM = {
    "id": "4012345678",
    "title": "Data Analyst",
    "companyName": "Acme Corp",
    "link": "https://www.linkedin.com/jobs/view/4012345678/",
    "location": "Hyderabad, India",
    "descriptionHtml": "<p>Own the <strong>dashboards</strong>.</p>",
    "salary": "₹6,00,000 - ₹9,00,000",
}


def test_linkedin_maps_a_real_shaped_item():
    session = FakeSession([LINKEDIN_ITEM])
    source = ApifyLinkedInSource("token", ["data analyst"], ["Hyderabad"], session=session)

    postings = source.fetch()

    assert len(postings) == 1
    posting = postings[0]
    assert posting.source == "apify_linkedin"
    assert posting.external_id == "4012345678"
    assert posting.company == "Acme Corp"
    assert posting.title == "Data Analyst"
    assert posting.url == LINKEDIN_ITEM["link"]
    assert "Own the dashboards." in posting.description
    assert "<" not in posting.description


def test_linkedin_skips_a_token_and_makes_no_request():
    session = FakeSession([LINKEDIN_ITEM])
    source = ApifyLinkedInSource("", ["data analyst"], ["Hyderabad"], session=session)

    assert source.fetch() == []
    assert session.calls == []


def test_linkedin_queries_every_role_by_location_pair():
    session = FakeSession([])
    source = ApifyLinkedInSource(
        "token", ["data analyst", "qa engineer"], ["Hyderabad", "Bangalore"], session=session
    )

    source.fetch()

    assert len(session.calls) == 4  # 2 roles x 2 locations
    first = session.calls[0]["json"]
    assert first["keywords"] == "data analyst"
    assert first["location"] == "Hyderabad"


def test_linkedin_drops_items_with_no_url():
    session = FakeSession([{**LINKEDIN_ITEM, "link": "", "applyUrl": ""}])
    source = ApifyLinkedInSource("token", ["data analyst"], ["Hyderabad"], session=session)

    assert source.fetch() == []


def test_linkedin_run_failure_returns_empty_not_raise(monkeypatch):
    class BrokenSession(requests.Session):
        def post(self, *args, **kwargs):
            raise requests.ConnectionError("boom")

    source = ApifyLinkedInSource("token", ["data analyst"], ["Hyderabad"], session=BrokenSession())
    assert source.fetch() == []


# ---------- Naukri mapping ----------

NAUKRI_ITEM = {
    "id": "job-998877",
    "url": "https://www.naukri.com/job-listings-data-analyst-998877",
    "title": "Data Analyst",
    "company": {"name": "Globex"},
    "description": {"full": "<p>SQL and Python required.</p>", "short": "SQL and Python."},
    "salary": {"label": "3-5 Lacs PA"},
    "mode": "Hybrid",
}


def test_naukri_maps_a_real_shaped_item():
    session = FakeSession([NAUKRI_ITEM])
    source = ApifyNaukriSource("token", ["data analyst"], ["Hyderabad"], session=session)

    postings = source.fetch()

    assert len(postings) == 1
    posting = postings[0]
    assert posting.source == "apify_naukri"
    assert posting.external_id == "job-998877"
    assert posting.company == "Globex"
    assert posting.location == "Hybrid"
    assert "SQL and Python required." in posting.description
    assert posting.salary_range == "3-5 Lacs PA"


def test_naukri_skips_without_a_token():
    session = FakeSession([NAUKRI_ITEM])
    source = ApifyNaukriSource("", ["data analyst"], ["Hyderabad"], session=session)

    assert source.fetch() == []
    assert session.calls == []


def test_naukri_drops_items_with_no_url():
    session = FakeSession([{**NAUKRI_ITEM, "url": ""}])
    source = ApifyNaukriSource("token", ["data analyst"], ["Hyderabad"], session=session)

    assert source.fetch() == []


def test_naukri_run_failure_returns_empty_not_raise():
    class BrokenSession(requests.Session):
        def post(self, *args, **kwargs):
            raise requests.Timeout("slow actor")

    source = ApifyNaukriSource("token", ["data analyst"], ["Hyderabad"], session=BrokenSession())
    assert source.fetch() == []


# ---------- wiring into search_agent ----------

def test_apify_sources_join_the_build_when_a_token_is_configured():
    import dataclasses

    from agents.search_agent import build_sources
    from config.settings import get_settings

    settings = get_settings()
    with_token = dataclasses.replace(settings, apify_api_token="token")

    names = {source.name for source in build_sources(with_token)}
    assert {"apify_linkedin", "apify_naukri"} <= names


def test_apify_sources_are_skipped_without_a_token():
    import dataclasses

    from agents.search_agent import build_sources
    from config.settings import get_settings

    # Explicit empty token rather than relying on .env lacking one - real
    # environments (like this project's, since 18 Aug 2026) can legitimately
    # have APIFY_API_TOKEN set, which must not make this test flaky.
    settings = get_settings()
    without_token = dataclasses.replace(settings, apify_api_token="")

    names = {source.name for source in build_sources(without_token)}
    assert "apify_linkedin" not in names
    assert "apify_naukri" not in names
