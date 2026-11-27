"""
Tests for campaign pacing.

The circuit breaker is the piece that matters. It must not fire on a tiny
sample - two bounces out of three sends is noise, and halting there would stop
a healthy campaign - and it must fire once the sample is real, because an
automated sender working steadily through a bad list is exactly how an account
earns a spam label.
"""

import pytest

from agents.campaign import (
    DEFAULT_MAX_BOUNCE_RATE,
    DEFAULT_MIN_SENDS_FOR_BREAKER,
    DEFAULT_RAMP,
    Allowance,
)


class TestRampShape:
    def test_still_ramps_rather_than_opening_flat(self):
        """Raised to 15/day on request, but the step-up is what matters."""
        assert DEFAULT_RAMP[0] < DEFAULT_RAMP[-1], "a flat rate is not a ramp"

    def test_increases_monotonically(self):
        assert list(DEFAULT_RAMP) == sorted(DEFAULT_RAMP)

    def test_tops_out_at_the_configured_goal(self):
        """Raised from 30 to 40 at the user's direction on 11 Aug 2026."""
        assert DEFAULT_RAMP[-1] == 40


class TestBreakerThresholds:
    def test_requires_a_meaningful_sample(self):
        """2 failures in 3 sends is 67% and must not halt anything."""
        assert DEFAULT_MIN_SENDS_FOR_BREAKER >= 20

    def test_ceiling_is_strict(self):
        """Industry guidance treats sustained bounce rates above ~5% as harmful."""
        assert 0.02 <= DEFAULT_MAX_BOUNCE_RATE <= 0.08


class TestAllowanceReporting:
    def test_halted_allowance_reports_why(self):
        allowance = Allowance(
            allowed=0, sent_today=0, remaining=0, day_index=3,
            bounce_rate=0.2, halted=True, reason="20% failures",
        )
        assert "HALTED" in allowance.line()
        assert "20% failures" in allowance.line()

    def test_normal_allowance_reports_the_numbers(self):
        allowance = Allowance(
            allowed=12, sent_today=5, remaining=7, day_index=2,
            bounce_rate=0.01, halted=False, reason="",
        )
        line = allowance.line()
        assert "12 allowed" in line and "5 sent" in line and "7 left" in line

    def test_halted_allowance_permits_nothing(self):
        allowance = Allowance(
            allowed=0, sent_today=99, remaining=0, day_index=9,
            bounce_rate=0.5, halted=True, reason="bad",
        )
        assert allowance.allowed == 0 and allowance.remaining == 0


class TestRampIsActuallyEnforced:
    """
    The ramp was computed but never consulted by the send path, so it was
    decorative: a run would go to the config ceiling regardless, and the
    circuit breaker could not stop anything.
    """

    def test_send_quota_consults_the_campaign_allowance(self):
        import ast
        from pathlib import Path

        source = Path("agents/outreach_agent.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        quota_fn = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "remaining_quota"
        )
        body = ast.get_source_segment(source, quota_fn) or ""
        assert "allowance" in body, "remaining_quota must consult the campaign ramp"
        assert "halted" in body, "a halted campaign must force the quota to zero"


class TestBreakerCanBeRecoveredFrom:
    """
    A halt has to be escapable or the protection becomes the outage.

    On 11 Aug 2026 the breaker halted the campaign at 4 failures in 26 sends.
    Clearing a 15.4% rate takes roughly forty more clean sends - which the halt
    itself forbids - so the campaign could never restart no matter how
    thoroughly the list was cleaned. The rate is now measured only from the
    last hygiene checkpoint, which makes fixing the cause the way out.
    """

    def _contact(self, conn):
        """One contact for the outreach rows to hang off; foreign keys are on."""
        return conn.execute(
            """
            INSERT INTO contacts (company, channel, email, source, source_url,
                                  confidence, verified, discovered_at)
            VALUES ('Acme', 'email', 'a@acme.com', 'compiled_list', '', 0.35, 1,
                    '2026-08-08T00:00:00+00:00')
            """
        ).lastrowid

    def _outreach(self, conn, status, when, contact_id):
        conn.execute(
            """
            INSERT INTO outreach (contact_id, company, channel, body, status,
                                  drafted_at, sent_at)
            VALUES (?, 'Acme', 'email', 'hi', ?, ?, ?)
            """,
            (contact_id, status, when, when),
        )

    def _after(self, timestamp: str, seconds: int) -> str:
        """A timestamp strictly after `timestamp` - avoids hardcoding a date
        that could land before or after `checkpoint()`'s real wall-clock stamp
        depending on when the suite happens to run."""
        from datetime import datetime, timedelta

        when = datetime.fromisoformat(timestamp) + timedelta(seconds=seconds)
        return when.isoformat(timespec="seconds")

    def test_bounces_from_before_a_cleaning_stop_counting(self):
        from agents.campaign import bounce_rate, last_cleaning
        from agents.list_hygiene import checkpoint
        from database.db import get_connection, init_db

        init_db()
        with get_connection() as conn:
            contact_id = self._contact(conn)
            for _ in range(4):
                self._outreach(conn, "failed", "2026-08-08T10:00:00+00:00", contact_id)
            for _ in range(22):
                self._outreach(conn, "sent", "2026-08-08T11:00:00+00:00", contact_id)

            rate_before, failed_before, _ = bounce_rate(conn)
            assert failed_before == 4 and rate_before > 0.15

            checkpoint(conn, checked=1283, retired=10, note="cleaned")
            since = last_cleaning(conn)
            self._outreach(conn, "sent", self._after(since, 1), contact_id)

            rate_after, failed_after, total_after = bounce_rate(conn)

        assert failed_after == 0, "a cleaned list must not inherit the old bounces"
        assert total_after == 1 and rate_after == 0.0

    def test_bounces_after_the_cleaning_still_count(self):
        """The escape hatch must not become a way to launder a bad list."""
        from agents.campaign import bounce_rate, last_cleaning
        from agents.list_hygiene import checkpoint
        from database.db import get_connection, init_db

        init_db()
        with get_connection() as conn:
            contact_id = self._contact(conn)
            checkpoint(conn, checked=10, retired=0, note="cleaned")
            since = last_cleaning(conn)
            for i in range(3):
                self._outreach(conn, "failed", self._after(since, i + 1), contact_id)
            self._outreach(conn, "sent", self._after(since, 4), contact_id)

            rate, failed, total = bounce_rate(conn)

        assert failed == 3 and total == 4 and rate == 0.75

    def test_a_database_that_has_never_been_cleaned_counts_everything(self):
        """No checkpoint means no cutoff - the breaker still works on day one."""
        from agents.campaign import bounce_rate
        from database.db import get_connection, init_db

        init_db()
        with get_connection() as conn:
            contact_id = self._contact(conn)
            self._outreach(conn, "failed", "2026-08-08T10:00:00+00:00", contact_id)
            self._outreach(conn, "sent", "2026-08-08T11:00:00+00:00", contact_id)
            rate, failed, total = bounce_rate(conn)

        assert failed == 1 and total == 2 and rate == 0.5
