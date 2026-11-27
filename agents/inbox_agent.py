"""
Delivery-failure detection: read the bounces back into the pipeline.

Sending is only half a send. Until the bounce is read, a dead address looks
exactly like a successful outreach - it sits in the tracker as `sent`, counts
against the daily quota, and gets counted as a company that heard from you.
Worse, it stays in `contacts` as a valid target and will be mailed again.

Bounces are also the thing that quietly destroys a job search. Mailbox
providers score a sender on how often their mail hits addresses that do not
exist; a few percent is normal, a run of them gets the account throttled or
filed straight to spam. The account doing the sending here is the same one a
recruiter would reply to, so protecting its reputation is not housekeeping -
it is the difference between reaching an inbox and not.

Scope is deliberately narrow. This reads *only* delivery-status notifications
from the mail system itself - never the user's ordinary correspondence - and
the only thing it does with them is mark the matching outreach row failed and
retire the address so it is never used again.
"""

from __future__ import annotations

import argparse
import email
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import Message as EmailMessage

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993

# Who reports a failure. Providers differ; all of them use one of these.
BOUNCE_SENDERS = ("mailer-daemon", "postmaster")

# A permanent failure means the address is wrong and will never work. A
# temporary one (4xx, "Delay") may still be delivered, so it must not retire
# the contact - treating a full mailbox as a dead address loses a real lead.
PERMANENT_MARKERS = (
    "address not found",
    "does not exist",
    "no such user",
    "user unknown",
    "recipient address rejected",
    "account that you tried to reach is disabled",
    "account that you tried to reach is inactive",
    "mailbox unavailable",
    "unrouteable address",
)
TEMPORARY_MARKERS = (
    "delivery status notification (delay)",
    "temporarily",
    "try again later",
    "quota exceeded",
    "mailbox full",
    "over quota",
)

_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_SMTP_CODE = re.compile(r"\b([45]\d\d)[- ]([\d.]+)?\s*(.{0,140})", re.DOTALL)

# Addresses that appear in every bounce report and are never the failed
# recipient: the reporting infrastructure itself.
_INFRASTRUCTURE = ("mailer-daemon", "postmaster", "googlemail.com", "google.com")


@dataclass(frozen=True)
class Bounce:
    """One delivery failure, as reported by the mail system."""

    recipient: str
    reason: str
    permanent: bool
    reported_at: str = ""

    def short_reason(self) -> str:
        return " ".join(self.reason.split())[:200]


def is_permanent(text: str) -> bool:
    """
    True if the failure means the address will never accept mail.

    Word markers are checked before the SMTP code because providers are
    inconsistent about including a code in the human-readable part but
    consistent in the words they use.

    The final fallback is the notification's own type. Gmail sends "(Delay)"
    while it is still retrying and "(Failure)" once it has given up, so a
    Failure report with no parseable code is still a dead address - reading it
    as temporary leaves a bad address in rotation to bounce again.
    """
    lowered = text.lower()
    if any(marker in lowered for marker in TEMPORARY_MARKERS):
        return False
    if any(marker in lowered for marker in PERMANENT_MARKERS):
        return True

    match = _SMTP_CODE.search(text)
    if match:
        return match.group(1).startswith("5")

    return "notification (failure)" in lowered or "delivery failure" in lowered


def failed_recipient(body: str, subject: str = "") -> str:
    """
    The address that failed, or "" if the report does not name one.

    A bounce body contains several addresses - the sender, the reporting
    daemon, support links - so infrastructure addresses are excluded and the
    first surviving one is taken, which is the recipient in every provider
    format seen so far.
    """
    for candidate in _ADDRESS.findall(f"{subject}\n{body}"):
        address = candidate.strip().rstrip(".")
        lowered = address.lower()
        if any(fragment in lowered for fragment in _INFRASTRUCTURE):
            continue
        return address
    return ""


def failure_reason(body: str) -> str:
    """The provider's explanation, trimmed to something readable."""
    match = _SMTP_CODE.search(body)
    if match:
        return " ".join(f"{match.group(1)} {match.group(3) or ''}".split())
    for marker in PERMANENT_MARKERS:
        index = body.lower().find(marker)
        if index >= 0:
            return " ".join(body[index:index + 140].split())
    return "delivery failed (reason not reported)"


def _plain_text(message: EmailMessage) -> str:
    """The readable part of a bounce, across the shapes providers send."""
    chunks: list[str] = []
    for part in message.walk():
        if part.get_content_type() in ("text/plain", "message/delivery-status"):
            try:
                payload = part.get_payload(decode=True)
            except Exception:
                continue
            if payload:
                chunks.append(payload.decode("utf-8", "replace"))
    return "\n".join(chunks)


def fetch_bounces(settings: Settings | None = None, days: int = 14) -> list[Bounce]:
    """
    Read delivery-failure reports from the last `days` days.

    Only messages from the mail system are opened. Ordinary mail is never
    fetched, so this cannot read a recruiter's reply or anything personal.
    """
    settings = settings or get_settings()
    if not settings.email_smtp_user or not settings.email_smtp_password:
        raise RuntimeError(
            "EMAIL_SMTP_USER / EMAIL_SMTP_PASSWORD are not set in .env - cannot "
            "check for bounces."
        )

    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
    bounces: list[Bounce] = []

    mailbox = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    try:
        mailbox.login(settings.email_smtp_user, settings.email_smtp_password)
        mailbox.select("INBOX", readonly=True)  # readonly: never alter the inbox

        seen: set[bytes] = set()
        for sender in BOUNCE_SENDERS:
            typ, data = mailbox.search(None, f'(FROM "{sender}" SINCE {since})')
            if typ != "OK" or not data or not data[0]:
                continue
            for message_id in data[0].split():
                if message_id in seen:
                    continue
                seen.add(message_id)

                typ, raw = mailbox.fetch(message_id, "(RFC822)")
                if typ != "OK" or not raw or not raw[0]:
                    continue
                message = email.message_from_bytes(raw[0][1])
                subject = str(message.get("Subject", ""))
                body = _plain_text(message)

                recipient = failed_recipient(body, subject)
                if not recipient:
                    continue

                combined = f"{subject}\n{body}"
                bounces.append(
                    Bounce(
                        recipient=recipient,
                        reason=failure_reason(body),
                        permanent=is_permanent(combined),
                        reported_at=str(message.get("Date", "")),
                    )
                )
    finally:
        try:
            mailbox.logout()
        except Exception:
            logger.debug("IMAP logout failed")

    return bounces


def apply_bounces(bounces: list[Bounce]) -> dict[str, int]:
    """
    Mark the matching outreach failed and retire permanently-dead addresses.

    A permanent failure retires the contact with its reason recorded, which is
    what keeps `pending_contacts` from ever drafting to it again. A temporary
    one marks the message failed but leaves the address alone, because the
    mailbox may simply have been full.

    A hard bounce is also recorded against the *domain*, which is where most of
    the value is. A compiled directory holds several people per employer under
    one address pattern, so a single failure is usually evidence about all of
    them - `list_hygiene.record_bounce` marks the siblings rather than letting
    the same mistake be rediscovered one send at a time.
    """
    from agents.list_hygiene import record_bounce, retire

    init_db()
    counts = {"matched": 0, "retired": 0, "unmatched": 0, "siblings_flagged": 0}

    with get_connection() as conn:
        for bounce in bounces:
            row = conn.execute(
                """
                SELECT o.id AS outreach_id, c.id AS contact_id
                  FROM outreach o
                  JOIN contacts c ON c.id = o.contact_id
                 WHERE LOWER(c.email) = ?
                 ORDER BY o.status = 'drafted', o.id DESC LIMIT 1
                """,
                (bounce.recipient.lower(),),
            ).fetchone()

            if row is None:
                counts["unmatched"] += 1
                logger.info(
                    "Bounce for %s does not match any outreach this system sent "
                    "- ignoring", bounce.recipient,
                )
                continue

            conn.execute(
                "UPDATE outreach SET status = 'failed', error = ? WHERE id = ?",
                (bounce.short_reason(), row["outreach_id"]),
            )
            counts["matched"] += 1

            if bounce.permanent:
                retire(
                    conn, row["contact_id"],
                    f"hard bounce: {bounce.short_reason()}", "no_mailbox",
                )
                counts["siblings_flagged"] += record_bounce(
                    conn, bounce.recipient, permanent=True
                )
                counts["retired"] += 1
                logger.warning(
                    "Retired %s permanently: %s", bounce.recipient, bounce.short_reason()
                )

    return counts


def check(days: int = 14, settings: Settings | None = None) -> dict[str, int]:
    """Read bounces and fold them into the database. Returns the counts."""
    bounces = fetch_bounces(settings, days=days)
    logger.info("Found %d delivery-failure report(s) in the last %d days", len(bounces), days)
    counts = apply_bounces(bounces)
    counts["found"] = len(bounces)

    try:
        from agents.tracker_agent import refresh

        refresh()
    except Exception as exc:
        logger.warning("Could not refresh the tracker (%s)", exc)

    return counts


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read delivery-failure reports and mark the failed outreach.",
        epilog=(
            "Only messages from the mail system are opened - ordinary mail is never "
            "read. Permanently dead addresses are retired so they are not mailed again."
        ),
    )
    parser.add_argument("--days", type=int, default=14, help="How far back to look.")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what bounced without changing anything.",
    )
    args = parser.parse_args()

    if args.dry_run:
        for bounce in fetch_bounces(days=args.days):
            kind = "PERMANENT" if bounce.permanent else "temporary"
            print(f"  [{kind:9s}] {bounce.recipient:38s} {bounce.short_reason()[:70]}")
        return

    counts = check(days=args.days)
    print(
        f"\n{counts['found']} bounce(s) found: {counts['matched']} matched to sent "
        f"outreach, {counts['retired']} address(es) retired, "
        f"{counts['unmatched']} unrelated."
    )
    if counts.get("siblings_flagged"):
        print(
            f"{counts['siblings_flagged']} other contact(s) at the same domains were "
            "flagged as risky - a shared address pattern that failed once is not "
            "trusted for the rest."
        )


if __name__ == "__main__":
    main()
