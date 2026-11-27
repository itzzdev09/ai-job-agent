"""Follow-ups: once, only when silent, and never without confirmation."""

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from agents.followup_agent import draft_follow_ups
from agents.outreach_agent import auto_send_eligible, load_drafts
from agents.reply_agent import record_replies
from config.settings import get_settings
from database.db import get_connection, init_db

NOW = datetime(2026, 11, 20, tzinfo=timezone.utc)


def sent(days_ago: int, retired: str | None = None) -> int:
    when = (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
    init_db()
    with get_connection() as conn:
        contact_id = conn.execute(
            "INSERT INTO contacts (company, name, email, source, confidence, "
            "discovered_at, retired_reason) VALUES ('Acme', 'Ann Rao', "
            "'ann@acme.test', 'company_site', 0.9, ?, ?)",
            (when, retired),
        ).lastrowid
        conn.execute(
            "INSERT INTO outreach (contact_id, company, channel, subject, body, status, "
            "drafted_at, sent_at) VALUES (?, 'Acme', 'email', 'Analyst role', 'hi', "
            "'sent', ?, ?)",
            (contact_id, when, when),
        )
    return contact_id


@pytest.fixture
def settings():
    return get_settings()


def test_an_unanswered_email_gets_one_follow_up(settings):
    sent(days_ago=7)

    assert len(draft_follow_ups(settings, now=NOW)) == 1
    assert draft_follow_ups(settings, now=NOW) == []

    [draft] = load_drafts()
    assert draft["subject"] == "Re: Analyst role"
    assert draft["body"].startswith("Hi Ann,")
    assert "13 November" in draft["body"]


@pytest.mark.parametrize("days_ago", [1, 45])
def test_too_recent_or_too_old_is_left_alone(settings, days_ago):
    sent(days_ago)
    assert draft_follow_ups(settings, now=NOW) == []


def test_a_retired_address_is_left_alone(settings):
    sent(days_ago=7, retired="hard bounce")
    assert draft_follow_ups(settings, now=NOW) == []


def test_someone_who_replied_is_left_alone(settings):
    record_replies({sent(days_ago=7): NOW.isoformat()})
    assert draft_follow_ups(settings, now=NOW) == []


def test_a_reply_after_drafting_removes_it_from_the_queue(settings):
    contact_id = sent(days_ago=7)
    draft_follow_ups(settings, now=NOW)
    record_replies({contact_id: NOW.isoformat()})
    assert load_drafts() == []


def test_follow_ups_are_never_auto_sent(settings):
    sent(days_ago=7)
    draft_follow_ups(settings, now=NOW)
    enabled = dataclasses.replace(
        settings, auto_send=dataclasses.replace(settings.auto_send, enabled=True)
    )

    eligible, reason = auto_send_eligible(load_drafts()[0], enabled)

    assert not eligible
    assert "by hand" in reason
