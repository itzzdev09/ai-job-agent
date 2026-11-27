"""
Tests for list hygiene.

The governing rule is that only *evidence* removes an address. A risk score is
a guess about an address nobody has checked, and a guess that deletes leads in
bulk is worse than the bounces it prevents - a job search has a limited supply
of employers, and a false positive here is an opportunity silently discarded.
So the tests below are mostly about what the module refuses to do.
"""

from datetime import datetime, timezone

import pytest

from agents.list_hygiene import (
    DOMAIN_DEAD,
    DOMAIN_OK,
    DOMAIN_SUSPECT,
    DOMAIN_UNKNOWN,
    HOLD_THRESHOLD,
    canary_filter,
    domain_status,
    is_role_alias,
    looks_temporary,
    probe_would_help,
    record_bounce,
    record_send,
    retire,
    score,
)
from database.db import get_connection, init_db


def add_contact(conn, email, company="Acme", source="compiled_list", verified=1):
    return conn.execute(
        """
        INSERT INTO contacts (company, channel, email, source, source_url,
                              confidence, verified, discovered_at)
        VALUES (?, 'email', ?, ?, '', 0.35, ?, ?)
        """,
        (company, email, source, verified,
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    ).lastrowid


class TestScoreNeverDeletes:
    """The score orders the queue. Nothing here is allowed to retire anything."""

    def test_an_ordinary_address_scores_low(self):
        """
        `first.last@employer.com` at a healthy domain is the bulk of the list
        and most of them are fine. Scoring these high would hold everything.
        """
        assert score("vikram.nair@keyco-demo.ai", "compiled_list").score < HOLD_THRESHOLD

    def test_every_address_that_sent_successfully_stays_queueable(self):
        """Regression: these five went out on 08 Aug 2026 and did not bounce."""
        for email in (
            "vikram.nair@keyco-demo.ai", "sneha.rao@cloudco-demo.com",
            "carlos@pixelco-demo.ai", "imran.demo@northwindgroup.com",
            "meena.d@hsn-demo-solutions.com",
        ):
            assert not score(email, "compiled_list").hold, f"{email} would be held"

    def test_score_is_bounded(self):
        risk = score("careers.int@dead.com", "compiled_list", DOMAIN_SUSPECT)
        assert 0.0 <= risk.score <= 1.0

    def test_reasons_are_given_whenever_a_score_is_raised(self):
        """A held address has to be able to explain itself to the person reviewing it."""
        risk = score("careers@stripe.com", "company_site")
        assert risk.hold and risk.reasons


class TestScoreCatchesTheStructuralBounces:
    """
    The three bounces with a structural cause. The other two -
    anita@softco-demo.com, kavita@webco-demo.in - are deliberately not caught: they
    are ordinary addresses at healthy domains and only a probe can settle them.
    """

    @pytest.mark.parametrize("email,source", [
        ("careers@stripe.com", "company_site"),
        ("hr@gadgetco-demo.com", "pattern"),
        ("nehakapoor.int@parcelco-demo.com", "social_post"),
    ])
    def test_held(self, email, source):
        assert score(email, source).hold

    @pytest.mark.parametrize("email", ["anita@softco-demo.com", "kavita@webco-demo.in"])
    def test_unpredictable_bounces_are_honestly_not_caught(self, email):
        """
        Documents a real limit rather than asserting a capability. If someone
        later raises the weights until these are held, they will also be
        holding several hundred good addresses in the same shape, and this test
        is where that trade-off should be argued.
        """
        assert not score(email, "compiled_list").hold


class TestRoleAliases:
    @pytest.mark.parametrize("local", ["careers", "hr", "jobs", "talent", "careers-india"])
    def test_recognised(self, local):
        assert is_role_alias(local)

    @pytest.mark.parametrize("local", ["harish", "jobin.thomas", "career.counsellor.amit"])
    def test_a_person_is_not_an_alias(self, local):
        """'harish' starts with 'hr' only if you match substrings, which is the bug."""
        assert not is_role_alias(local)


class TestTemporaryMarkers:
    @pytest.mark.parametrize("local", ["nehakapoor.int", "raj.ext", "priya.intern"])
    def test_recognised(self, local):
        assert looks_temporary(local)

    @pytest.mark.parametrize("local", [
        "vinth.kumar", "interior.designer", "arun.internal", "sunita", "winter.singh",
    ])
    def test_not_tripped_by_a_substring(self, local):
        """Matching 'int' inside 'vinth' or 'winter' would condemn real people."""
        assert not looks_temporary(local)

    @pytest.mark.parametrize("local", [
        "rohan.mehta2", "demouser7", "sample04", "arun.kumar2", "j30",
    ])
    def test_a_trailing_digit_is_not_a_signal(self, local):
        """
        Regression. Treating a trailing digit as a disambiguator held 30
        addresses: 22 were ordinary personal Gmails where a digit only means
        the handle was taken, and `rohan.mehta2@bigco-demo.com` - the one corporate
        case this campaign actually mailed - delivered fine. One counter-example
        and no supporting evidence is not enough to hold anyone.
        """
        assert not looks_temporary(local)


class TestDomainMemory:
    def test_a_bounce_marks_the_domain_and_its_siblings(self):
        """
        The point of the whole mechanism: one failure teaches the rest. Four
        contacts at one employer under a guessed pattern should cost one
        bounce, not four.
        """
        init_db()
        with get_connection() as conn:
            add_contact(conn, "dead.person@acme.com")
            for name in ("a.one@acme.com", "b.two@acme.com", "c.three@acme.com"):
                add_contact(conn, name)

            flagged = record_bounce(conn, "dead.person@acme.com", permanent=True)

            assert flagged == 3
            assert domain_status(conn, "acme.com") == DOMAIN_SUSPECT
            for row in conn.execute("SELECT risk_score FROM contacts WHERE email LIKE '%@acme.com'"):
                assert (row["risk_score"] or 0) >= HOLD_THRESHOLD or row["risk_score"] is None

    def test_a_temporary_failure_teaches_nothing(self):
        """A full mailbox says nothing about the address, let alone its neighbours."""
        init_db()
        with get_connection() as conn:
            add_contact(conn, "someone@acme.com")
            assert record_bounce(conn, "someone@acme.com", permanent=False) == 0
            assert domain_status(conn, "acme.com") == DOMAIN_UNKNOWN

    def test_a_good_send_never_clears_an_earlier_bounce(self):
        """
        One success does not undo evidence of a bad pattern - a domain with a
        dead mailbox in it stays suspect until a human says otherwise.
        """
        init_db()
        with get_connection() as conn:
            add_contact(conn, "dead@acme.com")
            record_bounce(conn, "dead@acme.com", permanent=True)
            record_send(conn, "alive@acme.com")
            assert domain_status(conn, "acme.com") == DOMAIN_SUSPECT

    def test_a_send_marks_a_fresh_domain_ok(self):
        init_db()
        with get_connection() as conn:
            record_send(conn, "someone@newco.com")
            assert domain_status(conn, "newco.com") == DOMAIN_OK


class TestRetire:
    def test_records_the_reason_not_just_the_flag(self):
        """
        Clearing `verified` alone made a bounced address indistinguishable from
        a pattern guess that was never checked, which lost the ability to tell
        what still needed checking.
        """
        init_db()
        with get_connection() as conn:
            contact_id = add_contact(conn, "gone@acme.com")
            retire(conn, contact_id, "hard bounce: 550 does not exist", "no_mailbox")

            row = conn.execute(
                "SELECT verified, retired_reason, mailbox_status, checked_at "
                "FROM contacts WHERE id = ?", (contact_id,),
            ).fetchone()

        assert row["verified"] == 0
        assert "550" in row["retired_reason"]
        assert row["mailbox_status"] == "no_mailbox"
        assert row["checked_at"]


class TestCanaryGate:
    def test_only_one_address_per_unproven_domain_is_released(self):
        init_db()
        rows = [
            {"email": "a@acme.com"}, {"email": "b@acme.com"},
            {"email": "c@acme.com"}, {"email": "solo@other.com"},
        ]
        release, held = canary_filter(rows)

        assert [r["email"] for r in release] == ["a@acme.com", "solo@other.com"]
        assert len(held) == 2

    def test_a_proven_domain_is_not_gated_again(self):
        """The cost is paid once per employer, not once per contact."""
        init_db()
        with get_connection() as conn:
            record_send(conn, "first@acme.com")

        release, held = canary_filter([{"email": "b@acme.com"}, {"email": "c@acme.com"}])
        assert len(release) == 2 and not held

    def test_a_suspect_domain_is_still_gated(self):
        """Being known-bad is not the same as being proven-good."""
        init_db()
        with get_connection() as conn:
            record_bounce(conn, "dead@acme.com", permanent=True)

        release, held = canary_filter([{"email": "b@acme.com"}, {"email": "c@acme.com"}])
        assert len(release) == 1 and len(held) == 1

    def test_order_is_preserved_so_the_best_candidate_is_the_canary(self):
        """
        The caller sorts by suitability before gating, so the address released
        must be the first one offered - sending the worst candidate first would
        make the canary answer the wrong question.
        """
        init_db()
        rows = [{"email": "best@acme.com"}, {"email": "worst@acme.com"}]
        release, _ = canary_filter(rows)
        assert release[0]["email"] == "best@acme.com"


class TestProbeTargeting:
    """Probe capacity is scarce; it should be spent where it gives an answer."""

    @pytest.mark.parametrize("host", [
        "acme-com.mail.protection.outlook.com",
        "aspmx.l.google.com",
        "mx.zoho.in",
    ])
    def test_reject_unknown_providers_are_worth_probing(self, host):
        assert probe_would_help(host)

    @pytest.mark.parametrize("host", ["mail.smallhost.co.in", "", "mx.unknown-vendor.net"])
    def test_everything_else_is_not(self, host):
        assert not probe_would_help(host)


class TestDeadDomainShortCircuits:
    def test_a_dead_domain_scores_maximum_and_says_why(self):
        risk = score("anyone@gone.com", "compiled_list", DOMAIN_DEAD)
        assert risk.score == 1.0 and risk.hold
