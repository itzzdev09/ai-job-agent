"""
Reply detection: notice when someone we wrote to answers.

Only mail *from an address this system has mailed* is looked up, and only its
headers are fetched - never the body - through a read-only mailbox. Everything
else in the inbox stays unread.

ponytail: matches on the exact address written to, so a colleague answering on
the recipient's behalf is missed. Storing Message-ID at send time and matching
In-Reply-To is the upgrade.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.message import Message
from email.utils import parsedate_to_datetime

# Subjects mail clients put on automatic answers that carry no marker header.
_AUTO_SUBJECTS = ("automatic reply", "auto reply", "auto-reply", "autoreply", "out of office")


def is_auto_reply(headers: Message) -> bool:
    """True for vacation notices and ticket receipts, which are not an answer."""
    if str(headers.get("Auto-Submitted", "no")).strip().lower() != "no":
        return True
    if headers.get("X-Autoreply") or headers.get("X-Autorespond"):
        return True
    if str(headers.get("Precedence", "")).strip().lower() in ("auto_reply", "bulk", "junk"):
        return True
    subject = str(headers.get("Subject", "")).strip().lower()
    return subject.startswith(_AUTO_SUBJECTS)


def replied_after(headers: Message, sent_at: str) -> str:
    """
    The reply's timestamp if it is a real answer to a send at `sent_at`, else "".

    IMAP's SINCE only has day granularity, so mail that arrived earlier on the
    day we wrote still has to be ruled out here.
    """
    if is_auto_reply(headers):
        return ""
    try:
        received = parsedate_to_datetime(str(headers.get("Date", "")))
    except (TypeError, ValueError):
        return ""
    if received.tzinfo is None:
        received = received.replace(tzinfo=timezone.utc)
    if received < datetime.fromisoformat(sent_at):
        return ""
    return received.astimezone(timezone.utc).isoformat(timespec="seconds")
