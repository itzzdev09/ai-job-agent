"""
Tests for the LinkedIn apply connector.

The route decision is the whole game. LinkedIn renders "Easy Apply" in the
similar-jobs sidebar of listings that are not Easy Apply, so reading page text
marks nearly everything as Easy Apply and sends the modal driver at pages with
no modal. Only the apply button's aria-label is trustworthy.
"""

import pytest

from agents.apply_linkedin import (
    ROUTE_EASY_APPLY,
    ROUTE_EXTERNAL,
    ROUTE_UNAVAILABLE,
    LinkedInJobState,
    SUBMIT_LABELS,
    ADVANCE_LABELS,
    is_linkedin_url,
    route_from_label,
)


class TestUrlRecognition:
    def test_recognises_job_urls(self):
        assert is_linkedin_url("https://www.linkedin.com/jobs/view/4450516658/")

    def test_rejects_other_boards(self):
        assert not is_linkedin_url("https://www.naukri.com/job-listings-x-123456")
        assert not is_linkedin_url("https://notlinkedin.com/jobs/1")


class TestRouteFromLabel:
    def test_easy_apply_label(self):
        assert route_from_label("Easy Apply to this job") == ROUTE_EASY_APPLY

    def test_company_website_label(self):
        assert route_from_label("Apply on company website") == ROUTE_EXTERNAL

    def test_missing_label_is_unavailable(self):
        assert route_from_label("") == ROUTE_UNAVAILABLE

    def test_unknown_label_defaults_to_external(self):
        """Assuming Easy Apply on an unknown label drives a modal that isn't there."""
        assert route_from_label("Apply now") == ROUTE_EXTERNAL

    def test_is_case_insensitive(self):
        assert route_from_label("EASY APPLY TO THIS JOB") == ROUTE_EASY_APPLY


class TestAdvanceLabels:
    def test_submit_is_never_an_advance_label(self):
        """The modal driver must never click its way through the final step."""
        for advance in ADVANCE_LABELS:
            assert not any(submit in advance for submit in SUBMIT_LABELS), (
                f"{advance!r} would make the driver click submit"
            )

    def test_review_is_an_advance_label(self):
        assert any("review" in label for label in ADVANCE_LABELS)


class TestState:
    def test_summary_flags_the_review_stop(self):
        state = LinkedInJobState(url="u", route=ROUTE_EASY_APPLY, reached_review=True)
        assert "AT REVIEW" in state.summary()

    def test_summary_names_the_external_host(self):
        state = LinkedInJobState(
            url="u", route=ROUTE_EXTERNAL,
            external_url="https://onetp.wd1.myworkdayjobs.com/en-US/x/job/y",
        )
        assert "myworkdayjobs.com" in state.summary()

    def test_blockers_are_reported(self):
        state = LinkedInJobState(url="u", blockers=["2 unanswered question(s)"])
        assert "BLOCKED" in state.summary()

    def test_default_route_is_unavailable(self):
        assert LinkedInJobState(url="u").route == ROUTE_UNAVAILABLE


class TestSafetyInterstitial:
    """
    Clicking "Apply on company website" does not navigate: LinkedIn shows a
    "Job search safety reminder" first, with a Continue the reader is meant to
    press. Five of seven handoffs in the first real run hit this and were
    misreported as "handoff led nowhere".
    """

    def test_source_reports_the_interstitial_rather_than_clicking_it(self):
        from pathlib import Path

        source = Path("agents/apply_linkedin.py").read_text(encoding="utf-8")
        assert "safety reminder" in source.lower()
        # The blocker text must reach the user; the agent must not press Continue.
        assert "continue it yourself" in source

    def test_interstitial_is_a_blocker_not_a_silent_skip(self):
        from agents.apply_linkedin import LinkedInJobState

        state = LinkedInJobState(
            url="u", blockers=["LinkedIn safety reminder - continue it yourself"]
        )
        assert "BLOCKED" in state.summary()
        assert "safety reminder" in state.summary()
