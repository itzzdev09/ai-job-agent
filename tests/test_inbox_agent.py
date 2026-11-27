"""
Tests for delivery-failure detection.

The distinction that matters is permanent versus temporary. Treating a full
mailbox as a dead address throws away a real lead; treating a dead address as
temporary leaves it in rotation to bounce again, and repeated bounces are what
get a sender throttled or filed to spam.

The bodies here are the shapes actually observed in the user's inbox.
"""

import pytest

from agents.inbox_agent import (
    Bounce,
    failed_recipient,
    failure_reason,
    is_permanent,
)

ADDRESS_NOT_FOUND = """
Address not found **

Your message wasn't delivered to careers@stripe.com because the address
couldn't be found, or is unable to receive mail.

The response was:
550 5.1.1 The email account that you tried to reach does not exist.
"""

INACTIVE = """
Your message wasn't delivered to nehakapoor.int@parcelco-demo.com
550 5.2.1 The email account that you tried to reach is inactive.
"""

MAILBOX_FULL = """
Delivery Status Notification (Delay)
The recipient's mailbox is full and cannot accept messages now.
452 4.2.2 Over quota, will try again later.
"""

GIVEN_UP = """
Delivery Status Notification (Failure)
Your message could not be delivered to hr@gadgetco-demo.com after several attempts.
"""


class TestPermanence:
    def test_address_not_found_is_permanent(self):
        assert is_permanent(ADDRESS_NOT_FOUND)

    def test_inactive_account_is_permanent(self):
        assert is_permanent(INACTIVE)

    def test_full_mailbox_is_temporary(self):
        """A full mailbox is a real lead; retiring it loses a contact."""
        assert not is_permanent(MAILBOX_FULL)

    def test_failure_notification_without_a_code_is_permanent(self):
        """Gmail sends (Delay) while retrying and (Failure) once it gives up."""
        assert is_permanent(GIVEN_UP)

    def test_4xx_code_is_temporary(self):
        assert not is_permanent("451 4.7.1 Try again later")


class TestRecipientExtraction:
    def test_pulls_the_failed_address(self):
        assert failed_recipient(ADDRESS_NOT_FOUND) == "careers@stripe.com"

    def test_ignores_the_reporting_infrastructure(self):
        body = (
            "From: mailer-daemon@googlemail.com\n"
            "Support: https://support.google.com/mail\n"
            "Your message wasn't delivered to real.person@company.in\n"
        )
        assert failed_recipient(body) == "real.person@company.in"

    def test_strips_a_trailing_full_stop(self):
        assert failed_recipient("failed for hr@gadgetco-demo.com.") == "hr@gadgetco-demo.com"

    def test_returns_blank_when_no_address_is_named(self):
        assert failed_recipient("Something went wrong.") == ""


class TestReason:
    def test_reports_the_smtp_response(self):
        assert "550" in failure_reason(INACTIVE)

    def test_falls_back_to_the_wording(self):
        assert "address not found" in failure_reason(
            "Address not found ** and no code here"
        ).lower()

    def test_never_returns_empty(self):
        assert failure_reason("total gibberish")


class TestBounce:
    def test_short_reason_is_collapsed_and_capped(self):
        bounce = Bounce(recipient="a@b.com", reason="x" * 400, permanent=True)
        assert len(bounce.short_reason()) <= 200

    def test_whitespace_is_normalised(self):
        bounce = Bounce(recipient="a@b.com", reason="550   too\n\n  many", permanent=True)
        assert bounce.short_reason() == "550 too many"
