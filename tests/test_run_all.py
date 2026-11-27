"""
Tests for the orchestrator and the auto-send trust ramp.

The stages are stubbed. What's under test is the contract that makes a daily
unattended run safe: one stage failing never stops the others, and nothing
auto-sends unless every condition holds.
"""

import dataclasses

import pytest

from agents.outreach_agent import auto_send_eligible
from agents.run_all import STAGE_NAMES, RunReport, StageResult, run, run_stage, standing
from config.settings import get_settings


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def stubbed_stages(monkeypatch):
    """Replace every stage with a counter so the run does no real work."""
    calls: list[str] = []

    def make(name, count=1):
        def stage(*_args, **_kwargs):
            calls.append(name)
            return count, f"{name} ok"
        return stage

    monkeypatch.setattr("agents.run_all.stage_resume", make("resume", 1))
    monkeypatch.setattr("agents.run_all.stage_discover", make("discover", 5))
    monkeypatch.setattr("agents.run_all.stage_apply", make("apply", 2))
    monkeypatch.setattr("agents.run_all.stage_posts", make("posts", 3))
    monkeypatch.setattr("agents.run_all.stage_contacts", make("contacts", 4))
    monkeypatch.setattr("agents.run_all.stage_hygiene", make("hygiene", 1))
    monkeypatch.setattr("agents.run_all.stage_followup", make("followup", 1))
    monkeypatch.setattr("agents.run_all.stage_draft", make("draft", 2))
    monkeypatch.setattr("agents.run_all.stage_send", make("send", 1))
    return calls


# ---------- resilience ----------

def test_a_failing_stage_does_not_stop_the_run(settings, monkeypatch, stubbed_stages):
    def explode(*_args, **_kwargs):
        raise RuntimeError("LinkedIn is logged out")

    monkeypatch.setattr("agents.run_all.stage_posts", explode)
    report = run(settings)

    assert report.get("posts").ok is False
    assert "logged out" in report.get("posts").detail
    # Everything downstream still ran.
    assert report.get("contacts").ok is True
    assert report.get("draft").ok is True
    assert report.get("send").ok is True


def test_every_stage_can_fail_and_the_run_still_reports(settings, monkeypatch):
    def explode(*_args, **_kwargs):
        raise RuntimeError("nope")

    # Derived from STAGE_NAMES rather than listed, so adding a stage without
    # covering it here fails loudly instead of quietly going untested.
    for stage in STAGE_NAMES:
        monkeypatch.setattr(f"agents.run_all.stage_{stage}", explode)

    report = run(settings)
    assert len(report.failed) == len(STAGE_NAMES)


def test_run_stage_records_a_failure_without_raising():
    report = RunReport()
    result = run_stage(report, "draft", lambda: (_ for _ in ()).throw(ValueError("boom")))
    assert result.ok is False
    assert report.failed == [result]


# ---------- stage selection ----------

def test_all_stages_run_by_default(settings, stubbed_stages):
    run(settings)
    assert stubbed_stages == list(STAGE_NAMES)


def test_only_runs_the_named_stages(settings, stubbed_stages):
    run(settings, stages=("draft", "send"))
    assert stubbed_stages == ["draft", "send"]


def test_no_browser_skips_the_post_stage(settings, stubbed_stages):
    """Hiring posts, applying, and the resume refresh all need the logged-in window."""
    run(settings, use_browser=False)
    assert "posts" not in stubbed_stages
    assert "apply" not in stubbed_stages
    assert "resume" not in stubbed_stages
    assert "discover" in stubbed_stages


# ---------- the standing summary ----------

def test_standing_reports_zeroes_on_an_empty_database():
    numbers = standing()
    assert numbers["jobs"] == 0
    assert numbers["sent_today"] == 0


def test_standing_counts_post_openings_separately():
    from agents.post_parser import ParsedPost, scan, store_post

    post = scan("We're hiring a Data Analyst! Mail cv@zylo.in", external_id="urn:1")
    post.parsed = ParsedPost(
        is_opening=True, company="Zylo", role="Data Analyst", reason="real"
    )
    store_post(post)

    numbers = standing()
    assert numbers["jobs"] == 1
    assert numbers["post_openings"] == 1
    assert numbers["contacts"] == 1  # the published address became a contact


# ---------- the trust ramp ----------

def make_draft(**overrides) -> dict:
    defaults = dict(
        channel="email", email="arjun@zylo.in", source="social_post",
        confidence=0.95, verified=1, subject="Junior Data Analyst role",
    )
    defaults.update(overrides)
    return defaults


def enabled(settings, **overrides):
    return dataclasses.replace(
        settings, auto_send=dataclasses.replace(settings.auto_send, enabled=True, **overrides)
    )


def test_auto_send_is_off_by_default(settings):
    """The shipped config must not send anything unattended."""
    assert settings.auto_send.enabled is False
    allowed, reason = auto_send_eligible(make_draft(), settings)
    assert allowed is False
    assert "off" in reason


def test_a_published_address_with_a_sound_draft_may_auto_send(settings):
    allowed, _ = auto_send_eligible(make_draft(), enabled(settings))
    assert allowed is True


@pytest.mark.parametrize(
    "override,expected_reason",
    [
        ({"source": "pattern"}, "not auto-sendable"),
        ({"confidence": 0.5}, "below"),
        ({"verified": 0}, "unverified"),
        ({"subject": ""}, "no subject"),
        ({"email": ""}, "no address"),
        ({"channel": "linkedin"}, "not an email channel"),
    ],
)
def test_each_condition_holds_a_draft_back(settings, override, expected_reason):
    allowed, reason = auto_send_eligible(make_draft(**override), enabled(settings))
    assert allowed is False
    assert expected_reason in reason


def test_guessed_addresses_can_never_auto_send_even_if_configured(settings):
    """A pattern guess is exactly what a human review is for."""
    permissive = enabled(settings, allowed_sources=["job_description"], min_confidence=0.0)
    allowed, _ = auto_send_eligible(make_draft(source="pattern", confidence=1.0), permissive)
    assert allowed is False


def test_linkedin_drafts_never_auto_send(settings):
    permissive = enabled(settings, min_confidence=0.0, allowed_sources=["social_post"])
    allowed, _ = auto_send_eligible(make_draft(channel="linkedin"), permissive)
    assert allowed is False
