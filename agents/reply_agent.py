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

import argparse
import email
import imaplib
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime

from agents.inbox_agent import IMAP_HOST, IMAP_PORT
from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

# How long after a send an answer is still looked for.
REPLY_WINDOW_DAYS = 60

_HEADERS = "(BODY.PEEK[HEADER.FIELDS (FROM DATE SUBJECT AUTO-SUBMITTED PRECEDENCE X-AUTOREPLY X-AUTORESPOND)])"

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


def awaiting_reply(now: datetime | None = None) -> dict[str, tuple[int, str]]:
    """
    {address: (contact_id, first_sent_at)} for everyone still silent.

    Verification pings are left out: they ask the recipient not to answer.
    """
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=REPLY_WINDOW_DAYS)).isoformat(timespec="seconds")
    init_db()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT c.id AS contact_id, LOWER(c.email) AS email, MIN(o.sent_at) AS sent_at
              FROM outreach o JOIN contacts c ON c.id = o.contact_id
             WHERE o.status = 'sent' AND o.kind != 'verification'
               AND o.sent_at >= ? AND c.email IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM outreach r
                                WHERE r.contact_id = c.id AND r.replied_at IS NOT NULL)
             GROUP BY c.id
            """,
            (since,),
        ).fetchall()
    return {row["email"]: (row["contact_id"], row["sent_at"]) for row in rows}


def find_replies(mailbox, waiting: dict[str, tuple[int, str]]) -> dict[int, str]:
    """{contact_id: replied_at} for each waiting address that has answered."""
    found: dict[int, str] = {}
    for address, (contact_id, sent_at) in waiting.items():
        # The address goes inside a quoted IMAP string; refuse one that could close it.
        if any(char in address for char in '"\\\r\n'):
            continue
        since = datetime.fromisoformat(sent_at).strftime("%d-%b-%Y")
        typ, data = mailbox.search(None, f'(FROM "{address}" SINCE {since})')
        if typ != "OK" or not data or not data[0]:
            continue
        for message_id in data[0].split():
            typ, raw = mailbox.fetch(message_id, _HEADERS)
            if typ != "OK" or not raw or not raw[0]:
                continue
            headers = email.message_from_bytes(raw[0][1])
            # FROM is a substring search: "ann@x.com" also matches "joann@x.com".
            if parseaddr(str(headers.get("From", "")))[1].lower() != address:
                continue
            replied_at = replied_after(headers, sent_at)
            if replied_at:
                found[contact_id] = replied_at
                break
    return found


def record_replies(replies: dict[int, str]) -> int:
    """Stamp every sent message to a contact who answered. Returns contacts marked."""
    init_db()
    with get_connection() as conn:
        for contact_id, replied_at in replies.items():
            conn.execute(
                "UPDATE outreach SET replied_at = ? "
                "WHERE contact_id = ? AND status = 'sent'",
                (replied_at, contact_id),
            )
    return len(replies)


def check(settings: Settings | None = None) -> int:
    """Look for new replies and record them. Returns how many contacts answered."""
    settings = settings or get_settings()
    if not settings.email_smtp_user or not settings.email_smtp_password:
        raise RuntimeError(
            "EMAIL_SMTP_USER / EMAIL_SMTP_PASSWORD are not set in .env - cannot "
            "check for replies."
        )

    waiting = awaiting_reply()
    if not waiting:
        return 0

    mailbox = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    try:
        mailbox.login(settings.email_smtp_user, settings.email_smtp_password)
        mailbox.select("INBOX", readonly=True)
        replies = find_replies(mailbox, waiting)
    finally:
        try:
            mailbox.logout()
        except Exception:
            logger.debug("IMAP logout failed")

    count = record_replies(replies)

    try:
        from agents.tracker_agent import refresh

        refresh()
    except Exception as exc:
        logger.warning("Could not refresh the tracker (%s)", exc)

    return count


def main() -> None:
    argparse.ArgumentParser(
        description="Check whether anyone you wrote to has replied.",
        epilog="Only headers of mail from addresses you contacted are read.",
    ).parse_args()
    print(f"\n{check()} new reply(ies).")


if __name__ == "__main__":
    main()
