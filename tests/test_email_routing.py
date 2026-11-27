"""
Tests for the two-account email design: primary sends, secondary only checks.

Corrected 11 Aug 2026 from an earlier version where risky-source contacts'
*real* outreach was routed through `secondary` too, on the theory that
isolating the bounce risk also isolated the reputation risk. the user's
explicit instruction: `secondary` must never advertise the job search, under
any circumstance. What's tested here instead:

1. **`account_for` always returns `primary`.** Real outreach never goes
   through `secondary` - full stop, regardless of source.
2. **`needs_verification` gates eligibility, not the sending account.** A
   source marked risky needs a `secondary`-account ping to clear before
   `primary` will draft it anything real. A contact is never contacted from
   both accounts, because `secondary` never contacts anyone about the job at
   all - see test_verification_pings.py for what it does send.
"""

import dataclasses

import pytest

from agents.outreach_agent import (
    Message,
    account_credentials,
    build_email,
    pending_contacts,
    remaining_quota,
    send_email,
    sent_today,
    store_draft,
)
from agents.recruiter_agent import Contact, store
import config.settings as settings_module
from config.settings import get_settings
from database.db import get_connection, init_db


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def settings_with_secondary(settings):
    """A settings object as if EMAIL_SMTP_USER_SECONDARY/PASSWORD were set."""
    secondary = dataclasses.replace(
        settings.email.secondary, smtp_user="burner@gmail.com", smtp_password="app-password",
    )
    email = dataclasses.replace(
        settings.email, secondary=secondary,
        source_routing={"compiled_list": "secondary", "pattern": "secondary"},
    )
    # Installed globally so code that calls get_settings() sees it too.
    settings_module._settings = dataclasses.replace(settings, email=email)
    return settings_module._settings


def mark_verified(email: str) -> None:
    """Give a contact a passing verification ping, as send_verification_pings would."""
    from datetime import datetime, timezone

    init_db()
    with get_connection() as conn:
        contact_id = conn.execute(
            "SELECT id FROM contacts WHERE email = ?", (email,)
        ).fetchone()["id"]
        conn.execute(
            """
            INSERT INTO outreach (contact_id, company, channel, subject, body,
                                  status, drafted_at, sent_at, sender, kind)
            VALUES (?, 'Acme', 'email', 'Quick check', 'hi', 'sent', ?, ?, 'secondary',
                    'verification')
            """,
            (contact_id, datetime.now(timezone.utc).isoformat(timespec="seconds"),
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )


class TestAccountFor:
    @pytest.mark.parametrize("source", ["compiled_list", "pattern", "job_description",
                                        "company_site", "social_post", "some_new_source"])
    def test_real_outreach_always_goes_through_primary(self, source, settings_with_secondary):
        """No source, however risky, ever routes real outreach to secondary."""
        assert settings_with_secondary.email.account_for(source) == "primary"


class TestNeedsVerification:
    def test_compiled_list_needs_a_check_when_secondary_is_configured(
        self, settings_with_secondary
    ):
        assert settings_with_secondary.email.needs_verification("compiled_list") is True

    def test_pattern_needs_a_check_when_secondary_is_configured(self, settings_with_secondary):
        assert settings_with_secondary.email.needs_verification("pattern") is True

    @pytest.mark.parametrize("source", ["job_description", "company_site", "social_post"])
    def test_published_sources_need_no_check(self, source, settings_with_secondary):
        assert settings_with_secondary.email.needs_verification(source) is False

    def test_an_unlisted_source_needs_no_check(self, settings_with_secondary):
        assert settings_with_secondary.email.needs_verification("some_new_source") is False

    def test_nothing_needs_verification_without_a_secondary_account(self, settings):
        """
        Built explicitly with no secondary credentials, regardless of what the
        real .env happens to have configured - a verification gate pointing at
        credentials that don't exist must not make a contact permanently
        undraftable.
        """
        empty_secondary = dataclasses.replace(
            settings.email.secondary, smtp_user="", smtp_password="",
        )
        unconfigured = dataclasses.replace(
            settings, email=dataclasses.replace(settings.email, secondary=empty_secondary),
        )
        assert unconfigured.email.secondary.configured is False
        assert unconfigured.email.needs_verification("compiled_list") is False

    def test_configured_is_false_with_only_one_credential(self, settings):
        half = dataclasses.replace(
            settings.email.secondary, smtp_user="only-user@gmail.com", smtp_password="",
        )
        assert half.configured is False


class TestVerificationGatesRealOutreach:
    """
    The eligibility rule this whole design leans on: a risky-source contact
    is invisible to pending_contacts until it has cleared a ping, and every
    contact - risky or not - is drafted at most once, always from `primary`.
    """

    def test_an_unpinged_risky_contact_is_not_offered(self, settings_with_secondary):
        store([Contact(company="Acme", email="a@acme.com", source="compiled_list",
                       confidence=0.35)])
        assert pending_contacts() == []

    def test_a_pinged_risky_contact_is_offered_and_assigned_to_primary(
        self, settings_with_secondary
    ):
        store([Contact(company="Acme", email="a@acme.com", source="compiled_list",
                       confidence=0.35)])
        mark_verified("a@acme.com")

        pending = pending_contacts()
        assert len(pending) == 1
        contact_id, contact = pending[0]

        outreach_id = store_draft(Message(
            contact_id=contact_id, company="Acme", channel="email", body="hi",
            sender=settings_with_secondary.email.account_for(contact.source),
        ))
        with get_connection() as conn:
            row = conn.execute(
                "SELECT sender FROM outreach WHERE id = ?", (outreach_id,)
            ).fetchone()
        assert row["sender"] == "primary"

    def test_a_published_source_contact_needs_no_ping(self, settings_with_secondary):
        store([Contact(company="Acme", email="b@acme.com", source="job_description",
                       confidence=0.9)])
        pending = pending_contacts()
        assert len(pending) == 1

        contact_id, contact = pending[0]
        outreach_id = store_draft(Message(
            contact_id=contact_id, company="Acme", channel="email", body="hi",
            sender=settings_with_secondary.email.account_for(contact.source),
        ))
        with get_connection() as conn:
            row = conn.execute(
                "SELECT sender FROM outreach WHERE id = ?", (outreach_id,)
            ).fetchone()
        assert row["sender"] == "primary"

    def test_a_verification_ping_never_counts_as_being_contacted_twice(
        self, settings_with_secondary
    ):
        """
        A ping is not outreach - it must not block the real message from
        going out once the contact clears it, and once drafted, the contact
        must not be offered again.
        """
        store([Contact(company="Acme", email="c@acme.com", source="compiled_list",
                       confidence=0.35)])
        mark_verified("c@acme.com")

        pending = pending_contacts()
        assert len(pending) == 1, "the ping must not have counted as contact"

        contact_id, _ = pending[0]
        store_draft(Message(contact_id=contact_id, company="Acme", channel="email", body="hi"))

        assert pending_contacts() == [], "now drafted for real - must not be offered again"
        with get_connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM outreach WHERE contact_id = ?", (contact_id,)
            ).fetchone()["n"]
        assert count == 2, "one verification row, one real outreach row - never more"

    def test_a_row_written_without_specifying_sender_defaults_to_primary(self):
        """
        The migration backfill's logic, exercised directly: the column default
        is 'primary', which is simply the truth for any row written before a
        secondary account existed - there was nothing else it could have been.
        """
        store([Contact(company="Acme", email="d@acme.com", source="company_site",
                       confidence=0.7)])
        init_db()
        with get_connection() as conn:
            contact_id = conn.execute(
                "SELECT id FROM contacts WHERE email = 'd@acme.com'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO outreach (contact_id, company, channel, body, drafted_at) "
                "VALUES (?, 'Acme', 'email', 'hi', '2026-08-01T00:00:00+00:00')",
                (contact_id,),
            )
            row = conn.execute(
                "SELECT sender FROM outreach WHERE contact_id = ?", (contact_id,)
            ).fetchone()
        assert row["sender"] == "primary"


class TestPerAccountCredentials:
    def test_primary_uses_the_env_configured_account(self, settings):
        creds = account_credentials(settings, "primary")
        assert creds.smtp_user == settings.email_smtp_user
        assert creds.smtp_password == settings.email_smtp_password

    def test_secondary_uses_its_own_credentials_not_primarys(self, settings_with_secondary):
        creds = account_credentials(settings_with_secondary, "secondary")
        assert creds.smtp_user == "burner@gmail.com"
        assert creds.smtp_password == "app-password"
        assert creds.smtp_user != settings_with_secondary.email_smtp_user

    def test_build_email_from_header_reflects_the_account_actually_used(
        self, settings_with_secondary
    ):
        contact = Contact(company="Acme", email="x@acme.com", source="compiled_list")
        message = build_email(
            contact, "Subject", "Body", settings_with_secondary, account="secondary",
        )
        assert "burner@gmail.com" in message["From"]

    def test_send_email_refuses_to_send_with_no_secondary_credentials(self, settings):
        """A routing rule pointing at unconfigured credentials must fail loudly, not silently."""
        from email.message import EmailMessage

        empty_secondary = dataclasses.replace(
            settings.email.secondary, smtp_user="", smtp_password="",
        )
        unconfigured = dataclasses.replace(
            settings, email=dataclasses.replace(settings.email, secondary=empty_secondary),
        )
        message = EmailMessage()
        message["To"] = "someone@acme.com"
        with pytest.raises(RuntimeError, match="SECONDARY"):
            send_email(message, unconfigured, account="secondary")


class TestPerAccountQuotaIsolation:
    """
    The point of the split: one account's history must not affect the other's
    quota or trigger the other's circuit breaker.
    """

    def _seed_sent(self, account: str, n: int, status: str = "sent"):
        from datetime import datetime, timezone

        init_db()
        with get_connection() as conn:
            contact_id = conn.execute(
                """
                INSERT INTO contacts (company, channel, email, source, source_url,
                                      confidence, verified, discovered_at)
                VALUES ('Acme', 'email', ?, 'compiled_list', '', 0.35, 1, ?)
                """,
                (f"seed-{account}@acme.com",
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            ).lastrowid
            for _ in range(n):
                conn.execute(
                    """
                    INSERT INTO outreach (contact_id, company, channel, body, status,
                                          drafted_at, sent_at, sender)
                    VALUES (?, 'Acme', 'email', 'hi', ?, ?, ?, ?)
                    """,
                    (contact_id, status,
                     datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     datetime.now(timezone.utc).isoformat(timespec="seconds") if status == "sent" else None,
                     account),
                )

    def test_sent_today_only_counts_its_own_account(self, settings_with_secondary):
        self._seed_sent("primary", 3)
        self._seed_sent("secondary", 5)

        assert sent_today(account="primary") == 3
        assert sent_today(account="secondary") == 5

    def test_a_bounce_run_on_secondary_does_not_reduce_primarys_quota(self, settings_with_secondary):
        from agents.campaign import DEFAULT_MIN_SENDS_FOR_BREAKER

        # Enough failures on secondary to trip its own breaker.
        self._seed_sent("secondary", DEFAULT_MIN_SENDS_FOR_BREAKER, status="failed")
        self._seed_sent("primary", 2)

        primary_quota = remaining_quota(settings_with_secondary, account="primary")
        secondary_quota = remaining_quota(settings_with_secondary, account="secondary")

        assert primary_quota > 0, "primary must be unaffected by secondary's bounces"
        assert secondary_quota == 0, "secondary's own breaker should have tripped"
