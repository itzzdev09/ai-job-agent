"""
Tests for pre-send verification.

The distinction that matters most is permanent versus transient. A DNS timeout
must never retire an address - doing so would quietly delete good leads from
the campaign - while a domain that does not resolve should never be mailed.
"""

import pytest

from agents.verify_agent import (
    STATUS_BAD_SYNTAX,
    STATUS_CATCH_ALL,
    STATUS_ERROR,
    STATUS_NO_MAILBOX,
    STATUS_NO_MX,
    STATUS_OK,
    Verdict,
    verify,
)


class TestSyntax:
    @pytest.mark.parametrize("bad", ["", "not-an-email", "a@b", "@nodomain.com", "two@@at.com"])
    def test_rejects_malformed(self, bad):
        assert verify(bad).status == STATUS_BAD_SYNTAX

    def test_accepts_a_normal_address(self):
        assert verify("someone@gmail.com").status == STATUS_OK


class TestFreeMail:
    def test_free_providers_skip_the_lookup(self):
        """gmail.com always has MX; spending a DNS query on it is waste."""
        verdict = verify("anyone@gmail.com")
        assert verdict.status == STATUS_OK
        assert "free mail" in verdict.detail


class TestVerdict:
    def test_only_ok_is_sendable(self):
        assert Verdict("a@b.com", STATUS_OK).sendable
        for status in (STATUS_NO_MX, STATUS_BAD_SYNTAX, STATUS_ERROR):
            assert not Verdict("a@b.com", status).sendable

    def test_lookup_failure_is_never_permanent(self):
        """A DNS timeout must not retire a good address."""
        assert not Verdict("a@b.com", STATUS_ERROR).permanently_bad

    def test_dead_verdicts_are_permanent(self):
        assert Verdict("a@b.com", STATUS_NO_MX).permanently_bad
        assert Verdict("a@b.com", STATUS_BAD_SYNTAX).permanently_bad


class TestProbeSendsNoMail:
    """
    Probing was added once bouncing 25% of sends proved more damaging to the
    sending reputation than asking the server first. The conversation must stop
    at RCPT TO: past that point a message would actually be delivered.
    """

    def test_probe_never_calls_data_or_send(self):
        from pathlib import Path

        source = Path("agents/verify_agent.py").read_text(encoding="utf-8")
        for forbidden in (".data(", ".send_message(", ".sendmail("):
            assert forbidden not in source, (
                f"{forbidden} would actually deliver mail during verification"
            )

    def test_probe_stops_at_rcpt(self):
        from pathlib import Path

        source = Path("agents/verify_agent.py").read_text(encoding="utf-8")
        assert ".rcpt(" in source, "the probe has to reach RCPT TO to learn anything"


class TestProbeVerdicts:
    def test_catch_all_is_not_treated_as_bad(self):
        """A server that accepts everything tells us nothing; keep the contact."""
        assert not Verdict("a@b.com", STATUS_CATCH_ALL).permanently_bad
        assert not Verdict("a@b.com", STATUS_CATCH_ALL).sendable

    def test_explicit_no_mailbox_retires_the_contact(self):
        assert Verdict("a@b.com", STATUS_NO_MAILBOX).permanently_bad

    def test_a_block_or_timeout_never_retires(self):
        """Greylisting and tarpitting must not delete good leads."""
        assert not Verdict("a@b.com", STATUS_ERROR).permanently_bad


class TestPort25Guard:
    """
    Consumer ISPs block outbound port 25, and the user's connection is one of
    them. Without this guard every probe times out and a run of timeouts reads
    as "these addresses look questionable" when no question was ever asked.
    """

    def test_probe_reports_the_block_rather_than_timing_out(self, monkeypatch):
        import agents.verify_agent as verifier

        monkeypatch.setattr(verifier, "port_25_reachable", lambda *a, **k: False)
        verdict = verifier.probe_mailbox("someone@example.com", "me@mine.com")

        assert verdict.status == verifier.STATUS_ERROR
        assert "port 25" in verdict.detail
        assert not verdict.permanently_bad, "a blocked port must never retire a contact"
