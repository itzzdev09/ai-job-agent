"""Reply detection: a vacation notice is not an answer, and neither is old mail."""

from email.message import Message

from agents.reply_agent import is_auto_reply, replied_after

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
