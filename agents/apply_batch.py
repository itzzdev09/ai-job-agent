"""
Daily apply stage: turn today's top-ranked, unattempted jobs into filed
applications - or, on LinkedIn, applications filled and left ready for you
to submit.

Three routes, three postures, because the underlying action carries
different risk on each:

- **ATS forms and company-site handoffs** (Greenhouse/Lever/Ashby/native) are
  tailored, compiled, and passed to `apply_agent.apply_to_job()`, which
  submits when `auto_submit` is on and every field-level check passes.
- **Naukri** goes through `apply_naukri.apply_batch()`, which files one-click
  applications directly - Naukri has no fill-then-review stage, so calling
  this at all is the submit decision, independent of `auto_submit`. A listing
  that instead hands off to the employer's own site is not one-click, so it is
  recorded `tailored` and followed up separately by
  `apply_naukri.apply_company_site_batch()` - fill-only, same posture as the
  ATS route. On 11 Aug 2026 that follow-up wasn't being called from here at
  all: 204 of 250 Naukri listings stuck at `tailored` were exactly this kind
  of handoff, sitting unreachable forever because `eligible_jobs()` excludes
  anything with an existing `applications` row. It runs from here now.
- **LinkedIn Easy Apply** goes through `apply_linkedin.run_batch()`, which
  fills every step up to the review screen. It clicks Submit only when
  `linkedin_auto_submit` is on (off by default): LinkedIn's terms treat
  automated submission as grounds for account restriction. See that module's
  docstring.

A job is tailored before an ATS/company-site attempt so the resume actually
matches the posting; one whose tailoring or compile fails is skipped rather
than sent out with a stale or generic resume.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)


@dataclass
class ApplyReport:
    """What one daily apply run did, across all three routes."""

    applied: list[tuple[int, str, str]] = field(default_factory=list)
    tailor_failed: list[tuple[int, str, str]] = field(default_factory=list)
    naukri_applied: int = 0
    naukri_skipped: int = 0
    naukri_company_site_filled: int = 0
    naukri_company_site_submitted: int = 0
    naukri_company_site_skipped: int = 0
    linkedin_prepared: int = 0
    linkedin_skipped: int = 0

    @property
    def count(self) -> int:
        return len(self.applied) + self.naukri_applied

    def detail(self) -> str:
        return (
            f"{len(self.applied)} ATS/company-site attempted, "
            f"{self.naukri_applied} Naukri filed, "
            f"{self.naukri_company_site_filled} Naukri handoff form(s) filled "
            f"({self.naukri_company_site_submitted} actually submitted), "
            f"{self.linkedin_prepared} LinkedIn ready for your review"
        )


def _tailor_and_compile(job_id: int, settings: Settings) -> bool:
    """Tailor main.tex toward this job and compile it. False on any failure."""
    from .compile_agent import CompileError, build
    from .tailor_agent import tailor

    with get_connection() as conn:
        row = conn.execute(
            "SELECT title, company, description FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if row is None or not (row["description"] or "").strip():
        return False

    target = f"{row['title']} at {row['company']}\n\n{row['description']}"
    slug = f"job_{job_id}"

    try:
        document, _result = tailor(target)
    except (ValueError, RuntimeError) as exc:
        # ValueError: the model's output failed validation. RuntimeError
        # (includes LLMUnavailable): the CLI/API call itself failed - most
        # often a timeout on a slow connection (agents/llm.py, 180s budget).
        # Either way this is one job's bad luck, not a reason to stop a
        # 45-job batch on job #2.
        logger.warning("Job %d: tailoring failed (%s)", job_id, exc)
        return False

    out_path = settings.paths.output / f"main_{slug}.tex"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(document.render(), encoding="utf-8")

    try:
        build(out_path, slug)
    except CompileError as exc:
        logger.warning("Job %d: compile failed (%s)", job_id, exc)
        return False
    return True


def eligible_ats_jobs(
    limit: int, conn, settings: Settings | None = None, max_per_company: int = 3,
) -> list:
    """
    Non-Naukri, non-LinkedIn, non-Glassdoor jobs not yet attempted, best match first.

    Naukri and LinkedIn (browser- or Apify-discovered) are excluded here
    because each has its own dedicated apply path above with its own
    submission rules; running them through the generic ATS form filler
    instead would either do nothing useful (LinkedIn's fields live inside a
    modal the generic filler never opens) or bypass Naukri's one-click
    semantics.

    apify_glassdoor is excluded for a different reason: the Actor's `url`
    field is a bare listing page, not an application form - Glassdoor's real
    apply flow lives behind a click on that page (often redirecting to the
    employer's own ATS) that the generic filler never triggers. Routing
    these through here guarantees "0 field(s) filled" every time - a wasted
    tailor+compile+Chrome round trip on every candidate. Confirmed live on
    16 Aug 2026: 4 straight apify_glassdoor jobs in one run each cost a full
    tailoring pass and landed on "No file input found". No dedicated
    Glassdoor apply path exists yet, so these sit in `jobs` for manual
    review via the tracker's URL column instead.

    Re-checked against `is_still_a_fit` before being returned - `jobs` is
    append-only, so a row stored before a title pattern like "SDE-IV" or
    "Forward Deployed Engineer" was known to need excluding would otherwise
    keep reaching the apply stage forever, regardless of any later fix here,
    because nothing else in this query re-evaluates it. Over-fetches 5x to
    have enough left after the re-check to still fill `limit`.

    Capped per company, ordering aside. A prolific poster (found live 11 Aug
    2026: highradius alone supplied 8 of one run's candidates, all of them
    landing on a company-site Greenhouse embed the field-filler couldn't
    parse) will always sort to the top on `relevance_score` alone - correct
    for any one listing, but a whole batch built that way spends the day
    hammering one employer's broken page instead of reaching anyone else.
    Capping first, then filling the rest of `limit` from whoever remains,
    is what actually diversifies the batch; sorting harder does not, because
    the same few employers would still win on merit every time.
    """
    from .search_agent import is_still_a_fit

    settings = settings or get_settings()
    rows = conn.execute(
        """
        SELECT id, title, company, url, description FROM jobs
         WHERE source NOT IN (
             'naukri', 'apify_naukri', 'linkedin', 'apify_linkedin', 'apify_glassdoor',
             'apify_indeed'
         )
           AND id NOT IN (SELECT job_id FROM applications)
           AND url != ''
         ORDER BY relevance_score DESC, id
         LIMIT ?
        """,
        (limit * 5,),
    ).fetchall()

    fit = [
        row for row in rows
        if is_still_a_fit(row["title"], row["description"], settings, row["url"])
    ]
    dropped = len(rows) - len(fit)
    if dropped:
        logger.info("%d candidate(s) dropped by the fit re-check (stale/too senior)", dropped)

    per_company: dict[str, int] = {}
    capped, overflow = [], []
    for row in fit:
        key = (row["company"] or "").strip().lower()
        if per_company.get(key, 0) < max_per_company:
            capped.append(row)
            per_company[key] = per_company.get(key, 0) + 1
        else:
            overflow.append(row)
    if len(capped) < limit:
        # Fewer distinct companies than `limit` needs - fill the rest from
        # the overflow rather than under-filling the batch.
        capped.extend(overflow[: limit - len(capped)])

    return capped[:limit]


def _record_failed_attempt(job_id: int, company: str, title: str, reason: str) -> None:
    """
    Record a failed tailor/apply attempt so eligible_ats_jobs() stops
    re-offering it every round. Status stays 'tailored' - the existing
    vocabulary the Excel tracker already understands - with the reason in
    notes so it's visible there, distinguishable from a genuinely prepared
    form by the absence of "field(s) filled".
    """
    with get_connection() as conn:
        row = conn.execute("SELECT source FROM jobs WHERE id = ?", (job_id,)).fetchone()
        source = row["source"] if row else "unknown"
        conn.execute(
            """
            INSERT INTO applications (job_id, company, role, source, status, notes)
            VALUES (?, ?, ?, ?, 'tailored', ?)
            ON CONFLICT (job_id) DO UPDATE SET notes = excluded.notes
            """,
            (job_id, company, title, source, reason[:200]),
        )


def run_ats_batch(limit: int, settings: Settings, assume_yes: bool) -> ApplyReport:
    """Tailor, compile, and apply to the top unattempted ATS/company-site jobs."""
    import time

    from .apply_agent import apply_to_job

    report = ApplyReport()
    init_db()
    with get_connection() as conn:
        candidates = eligible_ats_jobs(limit, conn, settings)

    if not candidates:
        logger.info("No unattempted ATS/company-site jobs found.")
        return report

    # A run on 11 Aug 2026 saw every job in a round fail instantly and
    # identically (the Claude CLI exiting 1 in ~2-3s, far faster than a real
    # model call) - consistent with a transient rate limit or local resource
    # exhaustion from calling the CLI back-to-back with no gap at all. Backing
    # off after each failure gives that room to clear, and stopping the batch
    # after several straight failures avoids burning through the rest of the
    # candidate list at a moment when nothing is going to succeed anyway.
    consecutive_failures = 0
    MAX_CONSECUTIVE_FAILURES = 6

    for job in candidates:
        if len(report.applied) >= limit:
            break
        if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            logger.warning(
                "%d consecutive failures - stopping this batch early rather than "
                "spending the rest of the candidate list on a bad moment.",
                consecutive_failures,
            )
            break

        try:
            if not _tailor_and_compile(job["id"], settings):
                report.tailor_failed.append((job["id"], job["company"], job["title"]))
                _record_failed_attempt(job["id"], job["company"], job["title"], "tailoring failed")
                consecutive_failures += 1
                time.sleep(min(3 * consecutive_failures, 30))
                continue
            fill = apply_to_job(job["id"], settings=settings, assume_yes=assume_yes)
        except Exception as exc:
            # Anything here - SystemExit from apply_to_job's own guard clauses,
            # a CDP handshake stall, a page crash, an unexpected DB read error
            # - is one job's bad luck. It used to go unrecorded so
            # eligible_ats_jobs() would offer it again next run, but a run on
            # 12 Aug 2026 showed what that actually does at scale: the same
            # handful of jobs sorted to the top of every round and got retried
            # forever, one of them burning $1.21 and 46 turns on a single
            # failed tailoring call before the run's own backoff kicked in.
            # Recording the attempt trades "retried immediately" for "offered
            # again another day" - worth it against a pool this size (380+).
            logger.warning("Job %d: apply failed (%s)", job["id"], exc)
            report.tailor_failed.append((job["id"], job["company"], job["title"]))
            _record_failed_attempt(job["id"], job["company"], job["title"], f"apply failed: {exc}")
            consecutive_failures += 1
            time.sleep(min(3 * consecutive_failures, 30))
            continue

        consecutive_failures = 0
        outcome = "submitted" if fill.submitted else "left for review"
        report.applied.append((job["id"], job["company"], outcome))

    return report


def run_daily(
    limit: int | None = None,
    settings: Settings | None = None,
    assume_yes: bool = True,
) -> ApplyReport:
    """
    Run all three apply routes against today's queue.

    `assume_yes` defaults to True: this is the unattended scheduled path, so
    there is no one at the keyboard to answer a confirm() prompt. It only
    skips the keystroke - `auto_submit` and LinkedIn's hard-coded
    never-submit rule are what actually decide what goes out.
    """
    settings = settings or get_settings()
    limit = limit if limit is not None else settings.daily_goals.applications
    init_db()

    report = run_ats_batch(limit, settings, assume_yes)

    try:
        from .apply_naukri import apply_batch as naukri_apply_batch

        naukri_result = naukri_apply_batch(limit, settings)
        report.naukri_applied = len(naukri_result.applied)
        report.naukri_skipped = len(naukri_result.skipped)
    except Exception as exc:
        logger.warning("Naukri apply batch failed (%s)", exc)

    try:
        from .apply_naukri import apply_company_site_batch

        # A separate, larger limit on purpose: this clears a standing backlog
        # (204 listings on 11 Aug 2026) rather than pacing new activity the way
        # the other two routes do, and it never submits anything - fill-only -
        # so there is no reputation or duplicate-application risk to pace against.
        site_result = apply_company_site_batch(limit * 3, settings)
        report.naukri_company_site_filled = len(site_result.applied)
        report.naukri_company_site_submitted = len(site_result.submitted)
        report.naukri_company_site_skipped = len(site_result.skipped)
    except Exception as exc:
        logger.warning("Naukri company-site follow-up failed (%s)", exc)

    try:
        from .apply_linkedin import run_batch as linkedin_run_batch

        linkedin_result = linkedin_run_batch(limit, settings)
        report.linkedin_prepared = len(linkedin_result.easy_apply) + len(linkedin_result.external)
        report.linkedin_skipped = len(linkedin_result.skipped)
    except Exception as exc:
        logger.warning("LinkedIn apply batch failed (%s)", exc)

    return report


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Run today's apply stage: ATS/company-site, Naukri, and LinkedIn.",
        epilog=(
            "ATS forms submit only if auto_submit is on. Naukri files immediately, "
            "regardless of auto_submit. LinkedIn Easy Apply stops at the review step "
            "unless linkedin_auto_submit is on - see agents/apply_linkedin.py."
        ),
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Max applications per route (default: daily_goals.applications).",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="Skip the submit confirmation on ATS forms. Has no effect unless auto_submit is on.",
    )
    parser.add_argument(
        "--no-discover", action="store_true",
        help=(
            "Skip the discovery pass this normally runs first. Use when you've "
            "just run search_agent yourself, or want to work the existing queue."
        ),
    )
    args = parser.parse_args()

    # Discover before applying, so the queue is fresh rather than a re-chew of
    # whatever was found the last time discovery happened to run. apply_batch
    # only ever *applied* before - a standalone run could spend its whole quota
    # re-attempting weeks-old listings. run_all has its own `discover` stage and
    # calls run_daily() directly, so this only fires on the standalone CLI.
    # use_browser=False: the Apify/ATS sources need no Chrome window, and the
    # browser LinkedIn/Naukri discovery sources are disabled in config anyway.
    if not args.no_discover:
        try:
            from .search_agent import search

            postings = search(get_settings(), use_browser=False)
            print(f"Discovery: {len(postings)} posting(s) seen this pass.\n")
        except Exception as exc:
            logger.warning("Pre-apply discovery failed (%s) - working the existing queue", exc)

    report = run_daily(limit=args.limit, assume_yes=args.yes)
    print(f"\nApply stage: {report.detail()}")
    if report.applied:
        print("\nATS/company-site:")
        for job_id, company, outcome in report.applied:
            print(f"  {job_id:5d}  {company[:24].ljust(24)}  {outcome}")
    if report.tailor_failed:
        print("\nSkipped (tailoring/compile failed):")
        for job_id, company, title in report.tailor_failed:
            print(f"  {job_id:5d}  {company[:24].ljust(24)}  {title[:46]}")
    print(
        "\nLinkedIn Easy Apply listings are open in Chrome at the review step - "
        "check and submit them yourself."
    )


if __name__ == "__main__":
    main()
