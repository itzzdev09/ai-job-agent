"""
The daily run: discover, target, write, send, report.

Every other agent does one job and can be run alone. This is the conductor -
the thing that turns nine tools into a system you run once a day and then walk
away from.

Design rules that matter here
-----------------------------
**No stage may take down the run.** LinkedIn can be logged out, a board can be
down, the model can refuse - each stage catches its own failures and the run
continues with what worked. A morning where only the ATS boards responded still
produces outreach.

**Stages are independent and skippable.** Discovery is cheap and safe; drafting
costs model calls; sending costs reputation. They are separated so a run can be
`--no-send` on a day you want to read everything first, or `--only draft` when
you already have contacts.

**The expensive work happens on the shortlist.** Discovery sees thousands of
postings and scores them with cheap deterministic rules. Only the top few reach
the model for tailoring and drafting, because that is where the cost is and
where it changes the outcome.
"""

from __future__ import annotations

import argparse
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

STAGE_NAMES = ("resume", "discover", "apply", "posts", "contacts", "hygiene", "followup", "draft", "send")


@dataclass
class StageResult:
    """What one stage did, or why it couldn't."""

    name: str
    ok: bool = True
    count: int = 0
    detail: str = ""

    def line(self) -> str:
        mark = " " if self.ok else "!"
        return f" {mark} {self.name:<10} {self.count:>4}  {self.detail}"


@dataclass
class RunReport:
    started_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    stages: list[StageResult] = field(default_factory=list)

    def add(self, result: StageResult) -> StageResult:
        self.stages.append(result)
        return result

    def get(self, name: str) -> StageResult | None:
        return next((stage for stage in self.stages if stage.name == name), None)

    @property
    def failed(self) -> list[StageResult]:
        return [stage for stage in self.stages if not stage.ok]


def run_stage(report: RunReport, name: str, work) -> StageResult:
    """
    Run one stage, catching everything.

    A stage that raises is recorded and the run carries on: the whole point of
    a daily pipeline is that a logged-out LinkedIn does not cost you the ATS
    boards, the contacts, or the drafts.
    """
    try:
        count, detail = work()
        return report.add(StageResult(name, ok=True, count=count, detail=detail))
    except Exception as exc:
        logger.warning("Stage %s failed: %s", name, exc)
        logger.debug("%s", traceback.format_exc())
        return report.add(StageResult(name, ok=False, detail=str(exc)[:160]))


# ---------- stages ----------

def stage_resume(settings: Settings) -> tuple[int, str]:
    """
    Re-upload the Naukri profile resume so its date stays current.

    Runs first, before discovery or applying, so it lands as early as
    possible in the scheduled run - see agents/apply_naukri.refresh_profile_resume
    for what this does and does not verify. Needs the browser up; skipped
    entirely on --no-browser runs same as posts/apply.
    """
    from .apply_naukri import refresh_profile_resume

    ok, detail = refresh_profile_resume(settings)
    return (1 if ok else 0), detail


def stage_discover(settings: Settings, use_browser: bool) -> tuple[int, str]:
    """Boards and, if the browser is up, LinkedIn and Naukri."""
    from .search_agent import search

    postings = search(settings, use_browser=use_browser)
    return len(postings), f"{len(postings)} postings ranked"


def stage_apply(settings: Settings, limit: int, assume_yes: bool) -> tuple[int, str]:
    """
    Apply to today's top-ranked, unattempted jobs.

    Needs the browser up for Naukri and LinkedIn; ATS/company-site forms work
    without it. See agents/apply_batch.py for what each route actually does -
    submission rules differ by board and are not this stage's call to make.
    """
    from .apply_batch import run_daily

    report = run_daily(limit=limit, settings=settings, assume_yes=assume_yes)
    return report.count, report.detail()


def stage_posts(settings: Settings, max_queries: int) -> tuple[int, str]:
    """Hiring posts from LinkedIn - the channel boards can't see."""
    from .post_discovery import discover_posts

    openings = discover_posts(settings, max_queries=max_queries)
    with_email = sum(1 for post in openings if post.contact_email)
    return len(openings), f"{with_email} with a published address"


def stage_contacts(settings: Settings, limit: int) -> tuple[int, str]:
    """Find hiring contacts for the companies that surfaced today."""
    from .recruiter_agent import companies_with_jobs, discover

    found = 0
    companies = companies_with_jobs(limit)
    for company in companies:
        try:
            found += len(discover(company, settings=settings))
        except Exception as exc:
            logger.warning("%s: contact discovery failed (%s)", company, exc)
    return found, f"across {len(companies)} companies"


def stage_hygiene(settings: Settings) -> tuple[int, str]:
    """
    Read yesterday's bounces and clean the list before writing to anyone.

    This runs before drafting, not after sending, because the whole point is
    that today's messages benefit from what yesterday's bounces revealed. A
    bounce also flags every other contact at the same domain, so the value is
    lost entirely if the reading happens after the drafts are already written.

    Failing here must not stop the run - an IMAP outage is not a reason to skip
    a day's outreach - but it does mean the run proceeds on yesterday's
    knowledge, so the reason is reported rather than swallowed.
    """
    from .list_hygiene import sweep

    read = 0
    detail = ""
    try:
        from .inbox_agent import check

        counts = check(days=7)
        read = counts.get("retired", 0)
        detail = f"{counts.get('found', 0)} bounce(s) read"
        if counts.get("siblings_flagged"):
            detail += f", {counts['siblings_flagged']} sibling(s) flagged"
    except Exception as exc:
        detail = f"could not read bounces ({type(exc).__name__}) - using what we knew"

    result = sweep()
    return read + result.retired, f"{detail}; {result.held} held, {result.retired} retired"


def stage_followup(settings: Settings, limit: int) -> tuple[int, str]:
    """
    Read new replies, then draft follow-ups to those still silent.

    If the reply check fails the stage fails with it, on purpose: chasing someone
    who may already have answered is worse than waiting a day.
    """
    from .followup_agent import draft_follow_ups
    from .reply_agent import check

    replies = check(settings)
    drafted = draft_follow_ups(settings, limit)
    return len(drafted), f"{replies} new reply(ies); follow-ups ready for review"


def stage_draft(settings: Settings, limit: int) -> tuple[int, str]:
    """Write outreach for contacts that don't have a message yet."""
    from .outreach_agent import draft_all

    drafted = draft_all(None, limit, settings)
    return len(drafted), "ready for review"


def stage_send(settings: Settings, assume_yes: bool) -> tuple[int, str]:
    """
    Send what's allowed to go: auto-send tier plus anything you confirm.

    One call covers both accounts - `send_drafts` already routes each draft
    through the account it was assigned at draft time and tracks their quotas
    independently, so there is nothing left for this stage to split.
    """
    from .outreach_agent import remaining_quota, send_drafts

    sent = send_drafts(None, settings, assume_yes=assume_yes)
    accounts = ["primary", "secondary"] if settings.email.secondary.configured else ["primary"]
    remaining = ", ".join(f"{a}: {remaining_quota(settings, account=a)}" for a in accounts)
    return sent, f"left in today's quota - {remaining}"


# ---------- the run ----------

def run(
    settings: Settings | None = None,
    stages: tuple[str, ...] = STAGE_NAMES,
    use_browser: bool = True,
    draft_limit: int = 15,
    contact_limit: int = 15,
    max_post_queries: int = 6,
    assume_yes: bool = False,
    apply_limit: int | None = None,
) -> RunReport:
    """Run the daily pipeline and return a report of what each stage did."""
    settings = settings or get_settings()
    init_db()
    report = RunReport()

    if "resume" in stages and use_browser:
        run_stage(report, "resume", lambda: stage_resume(settings))

    if "discover" in stages:
        run_stage(report, "discover", lambda: stage_discover(settings, use_browser))

    if "apply" in stages and use_browser:
        limit = apply_limit if apply_limit is not None else settings.daily_goals.applications
        run_stage(report, "apply", lambda: stage_apply(settings, limit, assume_yes))

    if "posts" in stages and use_browser:
        run_stage(report, "posts", lambda: stage_posts(settings, max_post_queries))

    if "contacts" in stages:
        run_stage(report, "contacts", lambda: stage_contacts(settings, contact_limit))

    if "hygiene" in stages:
        run_stage(report, "hygiene", lambda: stage_hygiene(settings))

    if "followup" in stages:
        run_stage(report, "followup", lambda: stage_followup(settings, draft_limit))

    if "draft" in stages:
        run_stage(report, "draft", lambda: stage_draft(settings, draft_limit))

    if "send" in stages:
        run_stage(report, "send", lambda: stage_send(settings, assume_yes))

    return report


def standing() -> dict[str, int]:
    """Where the search stands overall, for the end-of-run summary."""
    init_db()
    with get_connection() as conn:
        def count(sql: str, params: tuple = ()) -> int:
            return conn.execute(sql, params).fetchone()["n"]

        today = datetime.now(timezone.utc).date().isoformat()
        return {
            "jobs": count("SELECT COUNT(*) AS n FROM jobs"),
            "post_openings": count("SELECT COUNT(*) AS n FROM jobs WHERE kind = 'social_post'"),
            "contacts": count("SELECT COUNT(*) AS n FROM contacts WHERE verified = 1"),
            "drafts": count("SELECT COUNT(*) AS n FROM outreach WHERE status = 'drafted'"),
            "sent_today": count(
                "SELECT COUNT(*) AS n FROM outreach WHERE status = 'sent' AND sent_at LIKE ?",
                (f"{today}%",),
            ),
            "sent_total": count("SELECT COUNT(*) AS n FROM outreach WHERE status = 'sent'"),
        }


def print_report(report: RunReport, settings: Settings) -> None:
    print("\n" + "=" * 62)
    print("  Daily run")
    print("=" * 62)
    for stage in report.stages:
        print(stage.line())

    numbers = standing()
    print("-" * 62)
    print(f"  {numbers['jobs']} jobs known ({numbers['post_openings']} from hiring posts), "
          f"{numbers['contacts']} verified contacts")
    print(f"  {numbers['drafts']} drafts pending, "
          f"{numbers['sent_today']} sent today, {numbers['sent_total']} all time")

    goal = settings.daily_goals.outreach
    if numbers["sent_today"] < settings.daily_goals.warn_below:
        print(f"\n  Short of target: {numbers['sent_today']} of {goal} today.")

    if report.failed:
        print("\n  Stages that failed:")
        for stage in report.failed:
            print(f"    {stage.name}: {stage.detail}")
        print("  (the run continued without them)")

    if numbers["drafts"]:
        print("\n  Review and send drafts:")
        print("    python -m agents.outreach_agent --list")
        print("    python -m agents.outreach_agent --send")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the whole pipeline: discover, find contacts, draft, send.",
        epilog=(
            "Stages are independent - a failure in one never stops the rest. "
            "Sending still respects the daily cap, the spacing, and the auto-send rules."
        ),
    )
    parser.add_argument(
        "--only", nargs="+", choices=STAGE_NAMES, default=None,
        help="Run only these stages (default: all).",
    )
    parser.add_argument(
        "--no-browser", action="store_true",
        help="Skip everything needing Chrome: resume refresh, LinkedIn, Naukri, hiring posts.",
    )
    parser.add_argument("--no-send", action="store_true", help="Draft but never send.")
    parser.add_argument("--draft-limit", type=int, default=15, help="Max drafts to write.")
    parser.add_argument("--contact-limit", type=int, default=15, help="Max companies to research.")
    parser.add_argument(
        "--apply-limit", type=int, default=None,
        help="Max applications per route (default: daily_goals.applications).",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help=(
            "Confirm every send, and every ATS-form submit if auto_submit is on. "
            "Naukri and LinkedIn ignore this flag - see agents/apply_batch.py. "
            "Sending still respects the daily cap and spacing regardless."
        ),
    )
    args = parser.parse_args()

    stages = tuple(args.only) if args.only else STAGE_NAMES
    if args.no_send:
        stages = tuple(name for name in stages if name != "send")

    settings = get_settings()
    report = run(
        settings,
        stages=stages,
        use_browser=not args.no_browser,
        draft_limit=args.draft_limit,
        contact_limit=args.contact_limit,
        assume_yes=args.yes,
        apply_limit=args.apply_limit,
    )
    print_report(report, settings)


if __name__ == "__main__":
    main()
