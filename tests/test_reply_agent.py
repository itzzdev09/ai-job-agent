"""Reply detection: a vacation notice is not an answer, and neither is old mail."""

from datetime import datetime, timezone
from email.message import Message

from agents.reply_agent import (
    awaiting_reply,
    find_replies,
    is_auto_reply,
    record_replies,
    replied_after,
)
from agents.tracker_agent import load_outreach
from database.db import get_connection, init_db

SENT_AT = "2026-11-10T09:00:00+00:00"


def headers(**values) -> Message:
    message = Message()
    for name, value in values.items():
        message[name.replace("_", "-")] = value
    return message


class TestAutoReplies:
    def test_a_normal_reply_is_not_automatic(self):
        assert not is_auto_reply(headers(Subject="Re: Data Analyst opening"))

    def test_auto_submitted_header(self):
        assert is_auto_reply(headers(Auto_Submitted="auto-replied"))

    def test_auto_submitted_no_means_a_person(self):
        assert not is_auto_reply(headers(Auto_Submitted="no"))

    def test_out_of_office_subject(self):
        assert is_auto_reply(headers(Subject="Out of Office: back Monday"))

    def test_bulk_precedence(self):
        assert is_auto_reply(headers(Precedence="bulk"))


class TestRepliedAfter:
    def test_later_mail_counts_and_is_normalised_to_utc(self):
        reply = headers(Date="Wed, 11 Nov 2026 10:30:00 +0530")
        assert replied_after(reply, SENT_AT) == "2026-11-11T05:00:00+00:00"

    def test_same_day_mail_before_the_send_does_not_count(self):
        reply = headers(Date="Tue, 10 Nov 2026 08:00:00 +0000")
        assert replied_after(reply, SENT_AT) == ""

    def test_unreadable_date_does_not_count(self):
        assert replied_after(headers(Date="yesterday"), SENT_AT) == ""

    def test_auto_reply_does_not_count(self):
        reply = headers(Date="Wed, 11 Nov 2026 10:00:00 +0000", Subject="Automatic reply")
        assert replied_after(reply, SENT_AT) == ""


class FakeMailbox:
    """Answers every search with one message carrying the given headers."""

    def __init__(self, sender: str):
        self.sender = sender

    def search(self, _charset, _query):
        return "OK", [b"1"]

    def fetch(self, _message_id, _parts):
        raw = f"From: {self.sender}\r\nDate: Wed, 11 Nov 2026 10:00:00 +0000\r\n\r\n"
        return "OK", [(b"1", raw.encode())]


def sent_contact(address: str = "ann@acme.test") -> int:
    init_db()
    with get_connection() as conn:
        contact_id = conn.execute(
            "INSERT INTO contacts (company, email, source, confidence, discovered_at) "
            "VALUES ('Acme', ?, 'company_site', 0.9, ?)",
            (address, SENT_AT),
        ).lastrowid
        conn.execute(
            "INSERT INTO outreach (contact_id, company, channel, body, status, drafted_at, "
            "sent_at) VALUES (?, 'Acme', 'email', 'hi', 'sent', ?, ?)",
            (contact_id, SENT_AT, SENT_AT),
        )
    return contact_id


class TestRecording:
    NOW = datetime(2026, 11, 12, tzinfo=timezone.utc)

    def test_a_reply_is_found_recorded_and_not_looked_for_again(self):
        contact_id = sent_contact()
        waiting = awaiting_reply(self.NOW)
        replies = find_replies(FakeMailbox("Ann <ann@acme.test>"), waiting)

        assert record_replies(replies) == 1
        assert list(replies) == [contact_id]
        assert awaiting_reply(self.NOW) == {}

    def test_a_lookalike_sender_is_ignored(self):
        sent_contact()
        mailbox = FakeMailbox("joann@acme.test")
        assert find_replies(mailbox, awaiting_reply(self.NOW)) == {}

    def test_an_address_with_r_in_it_is_still_searched(self):
        sent_contact("rahul@acme.test")
        mailbox = FakeMailbox("rahul@acme.test")
        assert find_replies(mailbox, awaiting_reply(self.NOW))

    def test_the_tracker_shows_who_replied(self):
        contact_id = sent_contact()
        record_replies({contact_id: SENT_AT})
        with get_connection() as conn:
            assert load_outreach(conn)[0][4] == "replied"
