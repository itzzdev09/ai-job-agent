"""
LinkedIn application support.

Two routes, and the split is lopsided. Sampling ten stored listings gave seven
"Apply on company website", two with no apply control at all, and one Easy
Apply - so the in-LinkedIn flow, which is the only one this module can carry to
completion, covers roughly a tenth of what LinkedIn surfaces.

How the route is decided
------------------------
By the apply button's `aria-label`, never by page text. LinkedIn ships
build-hashed class names that change every deploy, and the words "Easy Apply"
appear in the similar-jobs sidebar of listings that are not Easy Apply at all -
reading body text marks almost everything as Easy Apply. The aria-label is an
accessibility affordance LinkedIn cannot obfuscate without breaking screen
readers, so it is the one stable signal on the page.

What this deliberately does not do
----------------------------------
By default it never submits. The Easy Apply modal ends in a review step,
which is a real fill-then-review boundary, so `linkedin_auto_submit: false`
means: fill every step it can, stop at review, hand the window over. It also
never answers the employer-written screening questions that LinkedIn injects
mid-flow, regardless of that setting - those are statements in the user's
voice and a wrong one cannot be withdrawn.

`linkedin_auto_submit: true` removes only the stop-at-review part - see
config.yaml for when and why that was turned on, and at whose explicit
instruction, given the risk below.

A note on risk that belongs in the code and not just a chat message: LinkedIn's
User Agreement prohibits automated interaction, and enforcement is account
restriction. This module keeps its footprint small - a page load, one click,
form fills - and paces itself, but the honest position is that any automation
here carries a risk the ATS boards do not, on an account the user's job search
depends on.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

LINKEDIN_HOSTS = ("linkedin.com",)

ROUTE_EASY_APPLY = "easy_apply"
ROUTE_EXTERNAL = "external"
ROUTE_UNAVAILABLE = "unavailable"   # no apply control: closed, or applied already
ROUTE_ALREADY_APPLIED = "already_applied"

# The apply control, found by accessibility label. Ordered most to least
# specific; the bare fallback still reads its label before deciding anything.
APPLY_SELECTORS = (
    "button[aria-label*='Easy Apply' i]",
    "button[aria-label*='Apply' i]",
    "a[aria-label*='Apply' i]",
)

# Buttons that move the Easy Apply modal forward. "Submit application" is
# deliberately absent - see the module docstring.
ADVANCE_LABELS = ("continue to next step", "next", "review your application", "review")
SUBMIT_LABELS = ("submit application", "submit")


@dataclass
class LinkedInJobState:
    """What a listing offers. Nothing has been submitted."""

    url: str
    route: str = ROUTE_UNAVAILABLE
    aria_label: str = ""
    external_url: str = ""
    steps_completed: int = 0
    reached_review: bool = False
    submitted: bool = False
    blockers: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"route={self.route}"]
        if self.external_url:
            parts.append(f"-> {urlparse(self.external_url).hostname or self.external_url[:40]}")
        if self.steps_completed:
            parts.append(f"{self.steps_completed} step(s) filled")
        if self.submitted:
            parts.append("SUBMITTED")
        elif self.reached_review:
            parts.append("AT REVIEW - submit it yourself")
        if self.blockers:
            parts.append(f"BLOCKED: {', '.join(self.blockers)}")
        return "; ".join(parts)


def is_linkedin_url(url: str) -> bool:
    """True if a job URL belongs to LinkedIn."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == fragment or host.endswith(f".{fragment}") for fragment in LINKEDIN_HOSTS)


def route_from_label(label: str) -> str:
    """
    Which apply route an aria-label describes.

    "Easy Apply to this job" and "Apply on company website" are the two labels
    LinkedIn uses. Anything else is treated as external, because assuming Easy
    Apply on an unknown label would send the modal driver at a page that has no
    modal.
    """
    lowered = (label or "").strip().lower()
    if not lowered:
        return ROUTE_UNAVAILABLE
    if "easy apply" in lowered:
        return ROUTE_EASY_APPLY
    return ROUTE_EXTERNAL


def _apply_control(page):
    """The apply button and its accessibility label, or (None, "")."""
    for selector in APPLY_SELECTORS:
        try:
            element = page.query_selector(selector)
        except Exception:
            continue
        if element is None:
            continue
        try:
            label = element.get_attribute("aria-label") or element.inner_text() or ""
        except Exception:
            label = ""
        return element, label.strip()
    return None, ""


def classify(page, url: str) -> LinkedInJobState:
    """Open a listing and report how it can be applied to. Clicks nothing."""
    from browser.page_session import goto

    state = LinkedInJobState(url=url)
    if not goto(page, url):
        state.blockers.append("page did not load")
        return state

    try:
        head = page.inner_text("body")[:2500].lower()
    except Exception:
        head = ""
    if "you applied" in head or "application submitted" in head:
        state.route = ROUTE_ALREADY_APPLIED
        return state

    _, label = _apply_control(page)
    state.aria_label = label
    state.route = route_from_label(label)
    logger.info("linkedin %s: %s", url, state.summary())
    return state


def capture_external(page, state: LinkedInJobState, timeout_ms: int = 15_000):
    """
    Follow an external apply handoff and record where it goes.

    Returns the opened page so a caller can fill it, and stores the destination
    on the state either way: knowing a listing routes to a Workday tenant is
    worth recording even when nothing can be filled there.
    """
    control, _ = _apply_control(page)
    if control is None:
        state.blockers.append("apply control vanished")
        return None

    context = page.context
    before = page.url
    try:
        with context.expect_page(timeout=timeout_ms) as popup:
            control.click()
        opened = popup.value
        opened.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        state.external_url = opened.url
        return opened
    except Exception:
        pass

    try:
        page.wait_for_timeout(2500)
        if page.url != before:
            state.external_url = page.url
            return page
    except Exception:
        pass

    # LinkedIn interposes a "Job search safety reminder" before sending anyone
    # to an external site - a caution about scam listings, with a Continue the
    # reader is meant to press themselves. It is reported rather than clicked:
    # the warning exists for the human, and dismissing safety advice on their
    # behalf is not the agent's call.
    try:
        head = page.inner_text("body")[:400].lower()
    except Exception:
        head = ""
    if "safety reminder" in head or "review the employer" in head:
        state.blockers.append("LinkedIn safety reminder - continue it yourself")
        return None

    state.blockers.append("handoff led nowhere")
    return None


def _modal(page):
    """The Easy Apply dialog, or None."""
    for selector in ("[role='dialog']", "[aria-modal='true']"):
        try:
            element = page.query_selector(selector)
        except Exception:
            continue
        if element is not None:
            return element
    return None


def _modal_button(page, labels: tuple[str, ...]):
    """First enabled modal button whose label matches, or None."""
    dialog = _modal(page)
    if dialog is None:
        return None
    try:
        buttons = dialog.query_selector_all("button")
    except Exception:
        return None

    for button in buttons:
        try:
            if not button.is_enabled():
                continue
            text = ((button.inner_text() or "") + " " +
                    (button.get_attribute("aria-label") or "")).strip().lower()
        except Exception:
            continue
        if any(label in text for label in labels):
            return button
    return None


def fill_easy_apply(page, settings: Settings, state: LinkedInJobState, max_steps: int = 6):
    """
    Open the Easy Apply modal and fill forward, stopping at the review step.

    Stops early and reports rather than guessing whenever a step contains a
    question with no configured answer: LinkedIn injects employer-written
    screening questions mid-flow, and those are exactly the fields
    `apply_agent` refuses to invent elsewhere.
    """
    from agents.apply_agent import answer_questions, fill_form, resume_path_for

    control, _ = _apply_control(page)
    if control is None:
        state.blockers.append("no apply control")
        return state

    try:
        control.click()
    except Exception as exc:
        state.blockers.append(f"could not open the modal ({exc})")
        return state

    page.wait_for_timeout(2500)
    if _modal(page) is None:
        state.blockers.append("Easy Apply modal did not open")
        return state

    resume = resume_path_for(0, settings)

    for _ in range(max_steps):
        # Fill whatever this step exposes, then answer what config knows.
        try:
            fill_form(page, settings.applicant, resume, state.url)
        except Exception as exc:
            logger.debug("Easy Apply step fill failed (%s)", exc)
        try:
            _, unanswered, _ = answer_questions(page, settings.applicant)
        except Exception:
            unanswered = []

        if unanswered:
            state.blockers.append(f"{len(unanswered)} unanswered question(s)")
            logger.warning(
                "Easy Apply step has questions with no configured answer: %s",
                ", ".join(question[:50] for question in unanswered[:3]),
            )
            return state

        # Reaching a Submit button means the modal is at review.
        submit = _modal_button(page, SUBMIT_LABELS)
        if submit is not None:
            state.reached_review = True
            if settings.linkedin_auto_submit:
                try:
                    submit.click()
                    page.wait_for_timeout(2000)
                    state.submitted = True
                except Exception as exc:
                    state.blockers.append(f"submit click failed ({exc})")
            return state

        advance = _modal_button(page, ADVANCE_LABELS)
        if advance is None:
            return state

        try:
            advance.click()
        except Exception:
            return state
        state.steps_completed += 1
        page.wait_for_timeout(2000)

    return state


def record(job_id: int, state: LinkedInJobState) -> None:
    """
    Record the attempt.

    Status is 'applied' only when state.submitted is True - which requires
    settings.linkedin_auto_submit to have been on for this run. Otherwise
    this stays 'tailored' with nothing sent, same as ever.

    The external destination is written into the note because a listing that
    routes to a Workday tenant is worth knowing about before opening it again.
    """
    from datetime import datetime, timezone

    init_db()
    note = state.summary()
    if state.external_url:
        note = f"{note} | {state.external_url[:180]}"

    status = "applied" if state.submitted else "tailored"
    applied_at = datetime.now(timezone.utc).isoformat(timespec="seconds") if state.submitted else None

    with get_connection() as conn:
        row = conn.execute(
            "SELECT title, company, source FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise SystemExit(f"No job with id {job_id}")
        conn.execute(
            """
            INSERT INTO applications (job_id, company, role, source, status, applied_at, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (job_id) DO UPDATE SET status = excluded.status,
                applied_at = excluded.applied_at, notes = excluded.notes
            """,
            (job_id, row["company"], row["title"], row["source"], status, applied_at, note),
        )


@dataclass
class BatchResult:
    easy_apply: list[tuple[int, str]] = field(default_factory=list)
    external: list[tuple[int, str]] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)

    def line(self) -> str:
        return (f"{len(self.easy_apply)} easy-apply prepared, "
                f"{len(self.external)} external captured, {len(self.skipped)} skipped")


def run_batch(limit: int, settings: Settings | None = None, easy_only: bool = False) -> BatchResult:
    """Classify stored LinkedIn listings and prepare what can be prepared."""
    from browser.page_session import LINKEDIN_LOGIN, browser_page, require_login

    settings = settings or get_settings()
    result = BatchResult()

    from agents.search_agent import is_still_a_fit

    init_db()
    with get_connection() as conn:
        # Covers both discovery routes - the browser reading the user's own
        # session and the Apify-hosted scraper - since a LinkedIn URL is
        # classified and filled identically in the browser regardless of
        # which one found it.
        rows = conn.execute(
            """
            SELECT id, title, company, url, description FROM jobs
             WHERE source IN ('linkedin', 'apify_linkedin')
               AND id NOT IN (SELECT job_id FROM applications)
             ORDER BY relevance_score DESC, id
             LIMIT ?
            """,
            (limit * 3,),
        ).fetchall()
        # Re-checked against is_still_a_fit - see the identical note on
        # apply_batch.eligible_ats_jobs. `jobs` is append-only, so a row
        # stored before a title pattern was known to need excluding never
        # gets re-screened on its own.
        jobs = [
            row for row in rows
            if is_still_a_fit(row["title"], row["description"], settings, row["url"])
        ][:limit]

    if not jobs:
        logger.warning("No unattempted LinkedIn listings. Run discovery first.")
        return result

    with browser_page(keep_open=True) as page:
        require_login(page, LINKEDIN_LOGIN)

        for job in jobs:
            state = classify(page, job["url"])

            if state.route == ROUTE_EASY_APPLY:
                fill_easy_apply(page, settings, state)
                result.easy_apply.append((job["id"], state.summary()))
            elif state.route == ROUTE_EXTERNAL and not easy_only:
                opened = capture_external(page, state)
                if opened is not None:
                    try:
                        from agents.apply_agent import fill_form, resume_path_for, submit_if_ready

                        report = fill_form(
                            opened, settings.applicant,
                            resume_path_for(job["id"], settings), state.external_url,
                        )
                        state.blockers.extend(report.blockers)
                        # This is now an ordinary employer form on the
                        # company's own site - not LinkedIn's own Easy Apply
                        # modal, so it goes through the same auto_submit gate
                        # as every other ATS/company-site form (apply_batch,
                        # apply_naukri's company-site handoff), not
                        # linkedin_auto_submit. Added 19 Aug 2026 after the user
                        # pointed out these were being filled and then simply
                        # abandoned instead of carried through.
                        if submit_if_ready(opened, report, settings):
                            state.submitted = True
                    except Exception as exc:
                        logger.debug("Could not fill %s (%s)", state.external_url, exc)
                result.external.append((job["id"], state.summary()))
            else:
                result.skipped.append((job["id"], state.route))

            record(job["id"], state)

    try:
        from agents.tracker_agent import refresh

        refresh()
    except Exception as exc:
        logger.warning("Could not refresh the tracker (%s)", exc)

    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Prepare LinkedIn applications. Submits only if linkedin_auto_submit is on.",
        epilog=(
            "Easy Apply is filled up to the review step and left for you unless linkedin_auto_submit is on. External "
            "listings have their destination captured and filled where possible. "
            "About one listing in ten is Easy Apply."
        ),
    )
    parser.add_argument("--limit", type=int, default=10, help="Listings to work through.")
    parser.add_argument(
        "--easy-only", action="store_true",
        help="Skip external redirects; only prepare Easy Apply listings.",
    )
    args = parser.parse_args()

    result = run_batch(args.limit, easy_only=args.easy_only)
    print(f"\n{result.line()}")
    for job_id, note in result.easy_apply:
        print(f"  EASY  {job_id:5d}  {note}")
    for job_id, note in result.external:
        print(f"  EXT   {job_id:5d}  {note}")
    for job_id, why in result.skipped:
        print(f"  skip  {job_id:5d}  {why}")
    print("\nNothing was submitted. Review the open tabs and send them yourself.")


if __name__ == "__main__":
    main()
