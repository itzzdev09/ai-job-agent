"""
Follow-ups: one polite second message to someone who has not answered.

Drafts only. They are sent by `outreach_agent --send` under the same daily cap
and spacing as everything else.

The text is a fixed template rather than a model call: a follow-up should add
no new claims, so there is nothing to generate.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone

from agents.outreach_agent import greeting_name, name_matches_email
from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Older than this and a "following up" note reads as a mistake - it also stops
# the first run after an upgrade from writing to months of past recipients.
STALE_AFTER_DAYS = 30


def due_follow_ups(
    settings: Settings, limit: int = 25, now: datetime | None = None
) -> list[dict]:
    """
    Sent emails old enough to chase, oldest first.

    One follow-up per contact, ever - a failed or skipped one counts. Anyone who
    replied or was retired is left alone.
    """
    days = settings.daily_goals.follow_up_after_days
    if days <= 0:
        return []
    now = now or datetime.now(timezone.utc)
    newest = (now - timedelta(days=days)).isoformat(timespec="seconds")
    oldest = (now - timedelta(days=STALE_AFTER_DAYS)).isoformat(timespec="seconds")

    init_db()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT o.contact_id, o.job_id, o.company, o.subject, o.sent_at,
                   c.email, c.name
              FROM outreach o JOIN contacts c ON c.id = o.contact_id
             WHERE o.kind = 'outreach' AND o.channel = 'email' AND o.status = 'sent'
               AND o.sent_at BETWEEN ? AND ?
               AND c.retired_reason IS NULL
               AND NOT EXISTS (
                   SELECT 1 FROM outreach x WHERE x.contact_id = o.contact_id
                      AND (x.kind = 'follow_up' OR x.replied_at IS NOT NULL))
             GROUP BY o.contact_id
             ORDER BY o.sent_at LIMIT ?
            """,
            (oldest, newest, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def follow_up_body(row: dict, sender_name: str) -> str:
    """The message itself. It promises no attachment because none is sent."""
    name, address = row["name"] or "", row["email"] or ""
    first = greeting_name(name, address) if name_matches_email(name, address) else ""
    greeting = f"Hi {first}," if first else "Hello,"
    sent = datetime.fromisoformat(row["sent_at"])
    return (
        f"{greeting}\n\n"
        f"I wrote to you on {sent.day} {sent:%B} about opportunities at "
        f"{row['company']} and am following up once, in case it got buried. "
        "I am still interested and happy to share anything useful.\n\n"
        "If now is not the right time, no problem, and I will not write again.\n\n"
        f"Thanks,\n{sender_name}"
    )


def draft_follow_ups(
    settings: Settings | None = None, limit: int = 25, now: datetime | None = None
) -> list[int]:
    """Store a draft for each due follow-up. Returns the new draft ids."""
    settings = settings or get_settings()
    drafted: list[int] = []
    rows = due_follow_ups(settings, limit, now)

    with get_connection() as conn:
        for row in rows:
            cursor = conn.execute(
                """
                INSERT INTO outreach (contact_id, job_id, company, channel, subject,
                                      body, status, drafted_at, sender, kind)
                VALUES (?, ?, ?, 'email', ?, ?, 'drafted', ?, 'primary', 'follow_up')
                """,
                (
                    row["contact_id"], row["job_id"], row["company"],
                    f"Re: {row['subject']}",
                    follow_up_body(row, settings.applicant.full_name),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            drafted.append(cursor.lastrowid)
            logger.info("Drafted a follow-up to %s", row["email"])

    return drafted


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check for replies, then draft follow-ups to those still silent."
    )
    parser.add_argument("--limit", type=int, default=10, help="How many to draft.")
    args = parser.parse_args()

    # Replies first: never chase someone who has already answered.
    from agents.reply_agent import check

    settings = get_settings()
    replies = check(settings)
    drafted = draft_follow_ups(settings, args.limit)
    print(f"\n{replies} new reply(ies), {len(drafted)} follow-up(s) drafted.")
    if drafted:
        print("Review and send:  python -m agents.outreach_agent --send")


if __name__ == "__main__":
    main()
