"""
Campaign pacing: how many messages may go out today, and when to stop entirely.

Two mechanisms, protecting two different things.

**The ramp** protects the account's standing with mailbox providers. A personal
Gmail that has never sent bulk mail and suddenly emits thirty cold messages in
a day looks exactly like a compromised account, because that is what a
compromised account does. Providers watch the *change* in behaviour as much as
the volume, so the allowance starts small and grows over days. This costs a
week of lower volume and buys a sending reputation that still works in month
two.

**The circuit breaker** protects against the list. Bounce rate is the number
providers score hardest, and a compiled directory can contain a run of dead
addresses that only reveals itself mid-campaign. Once enough messages have gone
out to make the rate meaningful, a rate above the threshold halts everything
rather than letting an automated sender work steadily through a bad list and
arrive at a spam label.

Both are deliberately hard to override. The failure they prevent - a sending
address that silently stops reaching inboxes - is invisible until long after it
happens, and unrecoverable on the timescale of a job search.

A halt has to be *escapable*, though, or the protection becomes the outage. The
breaker measures only sends made since the list was last cleaned, so the way
out is to fix the cause rather than to wait: run `agents.inbox_agent` and
`agents.list_hygiene`, and the rate is recomputed against the cleaned list.

Everything here is computed **per account**. `config.yaml`'s `email.secondary`
and `source_routing` let a risky tier of contacts (a compiled directory of
unknown age) route through a separate sending identity from the one recruiters
reply to. Each account gets its own ramp, its own day index, and its own
bounce rate - a bad run against the secondary account must not halt the
primary one, and vice versa, because they are protecting two different
reputations that have nothing to do with each other.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Messages allowed on each day of sending, by how many days the account has
# already sent on. Beyond the end of the ramp the last value holds.
#
# Raised from (5, 8, 12, ...) to (22, 25, 30) at the user's explicit direction on
# 08 Aug 2026, then the plateau raised again to 40 on 11 Aug 2026 - explicitly
# scoped to the *primary* account only. Days 1-2 (22, 25) are left as they were:
# they already happened, and this only changes what day 3 onward allows. Still
# a ramp rather than a flat 40: the jump from zero to volume is the part
# providers score, not the volume itself. The circuit breaker below is what now
# carries most of the protection, so it must not be relaxed to match.
#
# Briefly raised to 80 on 22 Aug 2026 as an explicit one-day exception to
# compensate for 3 days (19-21 Aug) of zero outreach caused by a pipeline
# failure - reverted back to 40 the same night once that catch-up finished.
DEFAULT_RAMP = (22, 25, 40)

# Bounce rate that halts the campaign, and how many sends must have happened
# before the rate is treated as meaningful. Two bounces out of three sends is
# noise; twelve out of two hundred is a pattern.
DEFAULT_MAX_BOUNCE_RATE = 0.06
DEFAULT_MIN_SENDS_FOR_BREAKER = 25


@dataclass(frozen=True)
class Allowance:
    """How much sending today permits, and why."""

    allowed: int
    sent_today: int
    remaining: int
    day_index: int
    bounce_rate: float
    halted: bool
    reason: str

    def line(self) -> str:
        if self.halted:
            return f"HALTED: {self.reason}"
        return (
            f"day {self.day_index + 1} of sending: {self.allowed} allowed, "
            f"{self.sent_today} sent, {self.remaining} left "
            f"(bounce rate {self.bounce_rate:.1%})"
        )


def _sending_days(conn, account: str = "primary") -> list[str]:
    """Distinct dates this account has actually sent on, oldest first."""
    rows = conn.execute(
        "SELECT DISTINCT substr(sent_at, 1, 10) AS day FROM outreach "
        "WHERE status = 'sent' AND sent_at IS NOT NULL AND sender = ? ORDER BY day",
        (account,),
    ).fetchall()
    return [row["day"] for row in rows if row["day"]]


def last_cleaning(conn) -> str | None:
    """When the contact list was last cleaned, or None if it never has been."""
    row = conn.execute(
        "SELECT MAX(ran_at) AS ran_at FROM hygiene_runs"
    ).fetchone()
    return row["ran_at"] if row and row["ran_at"] else None


def bounce_rate(conn, account: str = "primary", window: int = 200) -> tuple[float, int, int]:
    """
    Failure rate over recent messages sent through this account. Returns
    (rate, failed, total).

    Measured over recent history rather than all time: a campaign that starts
    badly and is fixed should be able to recover, and one that starts well then
    degrades must not be protected by its own early success.

    Counted only from the last cleaning run, and that is what makes the breaker
    survivable. Without the cutoff it deadlocks: on 11 Aug 2026 four of the
    first twenty-six sends bounced, which halted the campaign, and clearing a
    15.4% rate needs about forty more clean sends - sends the halt itself
    forbids. The bounces stay in the audit trail either way; what the cutoff
    changes is that they stop being evidence against a list they were never
    drawn from.

    Also filtered by account, for the same reason: a bounce against the
    secondary account is evidence about the compiled-list tier it was sent to,
    not about whatever the primary account has been doing.
    """
    since = last_cleaning(conn)
    if since:
        rows = conn.execute(
            "SELECT status FROM outreach WHERE status IN ('sent', 'failed') "
            "AND sender = ? AND COALESCE(sent_at, drafted_at) > ? ORDER BY id DESC LIMIT ?",
            (account, since, window),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT status FROM outreach WHERE status IN ('sent', 'failed') "
            "AND sender = ? ORDER BY id DESC LIMIT ?", (account, window),
        ).fetchall()

    total = len(rows)
    if not total:
        return 0.0, 0, 0
    failed = sum(1 for row in rows if row["status"] == "failed")
    return failed / total, failed, total


def allowance(
    settings: Settings | None = None, ramp: tuple[int, ...] = DEFAULT_RAMP,
    account: str = "primary",
) -> Allowance:
    """
    Today's sending allowance for one account, after its own ramp and breaker.

    Each account ramps from its own first send and is halted by its own bounce
    rate - a secondary account used for the riskiest tier of contacts is
    *expected* to run hotter than the primary one, and must not be able to
    starve the primary account's quota by tripping a shared breaker, nor be
    protected by the primary account's clean history.
    """
    settings = settings or get_settings()
    init_db()
    today = datetime.now(timezone.utc).date().isoformat()

    with get_connection() as conn:
        days = _sending_days(conn, account)
        sent_today = conn.execute(
            "SELECT COUNT(*) AS n FROM outreach WHERE status = 'sent' AND sender = ? "
            "AND substr(sent_at, 1, 10) = ?", (account, today),
        ).fetchone()["n"]
        rate, failed, total = bounce_rate(conn, account)

    # Day index counts prior sending days, so a first send today is day 1.
    day_index = len([day for day in days if day != today])

    if total >= DEFAULT_MIN_SENDS_FOR_BREAKER and rate > DEFAULT_MAX_BOUNCE_RATE:
        return Allowance(
            allowed=0, sent_today=sent_today, remaining=0, day_index=day_index,
            bounce_rate=rate, halted=True,
            reason=(
                f"[{account}] {failed} of the last {total} messages failed ({rate:.1%}), "
                f"above the {DEFAULT_MAX_BOUNCE_RATE:.0%} ceiling. Clean the list before "
                "sending more:\n"
                "  python -m agents.inbox_agent      # read the bounces back in\n"
                "  python -m agents.list_hygiene     # retire the dead, hold the risky\n"
                "The hygiene run records a checkpoint, and the rate is then measured "
                "only from that point - so a cleaned list starts from a clean slate "
                "instead of being judged forever on the sends that caused the halt."
            ),
        )

    ramped = ramp[min(day_index, len(ramp) - 1)]
    # The config ceiling still wins: the ramp may only ever be more cautious.
    ceiling = min(settings.daily_goals.outreach, settings.daily_goals.outreach_hard_ceiling)
    allowed = min(ramped, ceiling)

    return Allowance(
        allowed=allowed, sent_today=sent_today, remaining=max(0, allowed - sent_today),
        day_index=day_index, bounce_rate=rate, halted=False, reason="",
    )


def plan(days: int = 14, settings: Settings | None = None,
         ramp: tuple[int, ...] = DEFAULT_RAMP, account: str = "primary") -> list[tuple[str, int]]:
    """A forward schedule for one account, for showing what its ramp means."""
    settings = settings or get_settings()
    ceiling = min(settings.daily_goals.outreach, settings.daily_goals.outreach_hard_ceiling)
    start = datetime.now(timezone.utc).date()

    current = allowance(settings, ramp, account)
    out = []
    for offset in range(days):
        index = current.day_index + offset
        out.append((
            (start + timedelta(days=offset)).isoformat(),
            min(ramp[min(index, len(ramp) - 1)], ceiling),
        ))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Show today's sending allowance and the schedule ahead.",
        epilog=(
            "The ramp protects the sending account's reputation; the circuit breaker "
            "halts the campaign if the bounce rate climbs. Neither is a suggestion."
        ),
    )
    parser.add_argument("--days", type=int, default=14, help="How far ahead to project.")
    parser.add_argument(
        "--account", choices=["primary", "secondary", "both"], default="primary",
        help=(
            "Which account's allowance to show. Defaults to primary only - "
            "secondary is a deliverability check, not part of outreach capacity, "
            "and the user asked (11 Aug 2026) not to have it counted alongside the "
            "real number by default. Pass --account secondary or both to see it."
        ),
    )
    args = parser.parse_args()

    settings = get_settings()
    accounts = ["primary", "secondary"] if args.account == "both" else [args.account]
    if "secondary" in accounts and not settings.email.secondary.configured:
        accounts = [a for a in accounts if a != "secondary"]
        if not accounts:
            print("\nNo secondary account is configured - see email.secondary in config.yaml.")
            return

    for account in accounts:
        today = allowance(settings, account=account)
        print(f"\n[{account}] {today.line()}")

        if today.halted:
            continue

        schedule = plan(args.days, settings, account=account)
        print(f"  schedule ({args.days} days, {sum(n for _, n in schedule)} messages total):")
        for day, count in schedule:
            print(f"    {day}   {count:3d}")

    print("\nSpacing between sends comes from daily_goals.min_seconds_between_emails.")


if __name__ == "__main__":
    main()
