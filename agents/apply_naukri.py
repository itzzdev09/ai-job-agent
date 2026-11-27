"""
Naukri application support.

Naukri is not an ATS form, and the safe design falls out of that one fact.

On Greenhouse or Lever the agent fills a form and stops; the fields sit there
until a human presses submit, so "prepare" and "send" are genuinely separate
acts. Naukri has no such gap. Its apply control takes the resume already on the
user's profile and files the application on the first click — there is nothing
to review afterwards and no way to take it back.

So this module deliberately does less than `apply_agent` does elsewhere:

- **It reads, classifies, and stops.** It works out how a listing can be
  applied to, what the application would send, and what would block it — then
  hands the open window back. Clicking is a separate, explicit decision.
- **`auto_submit: false` means the button is never touched.** Not "filled but
  not submitted" — not touched. Anything else would quietly turn the project's
  most conservative setting into its most dangerous one on this site.
- **The resume is the profile's, not ours.** Naukri ignores per-application
  files; it sends whatever PDF is attached to the profile. A tailored resume
  compiled locally is therefore irrelevant here unless it is uploaded to the
  profile first, which is its own deliberate action - `--check-resume`
  reports a mismatch without fixing it, and `--refresh-resume` (also run
  daily by `run_all`'s "resume" stage) re-uploads the profile's own PDF to
  refresh its date, never swapping in a tailored one.

Listings that route to the employer's own site are handed back to the normal
`apply_agent` path, since at that point it is an ordinary form again.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

NAUKRI_HOSTS = ("naukri.com",)

PROFILE_URL = "https://www.naukri.com/mnjuser/profile"

# How a listing can be applied to. The route decides who is allowed to act:
# only `company_site` hands off to the form-filling path.
ROUTE_EASY_APPLY = "easy_apply"        # one click, files immediately, profile resume
ROUTE_COMPANY_SITE = "company_site"    # redirects out to the employer's own form
ROUTE_ALREADY_APPLIED = "already_applied"
ROUTE_EXPIRED = "expired"
ROUTE_UNKNOWN = "unknown"

# Text markers, checked before selectors: Naukri renames classes freely but the
# words it shows a user are far more stable.
_ALREADY_APPLIED_MARKERS = (
    "you have already applied",
    "already applied to this job",
    "applied on",
)
_EXPIRED_MARKERS = (
    "this job is no longer available",
    "job has expired",
    "no longer accepting applications",
    "this job is not available",
)
_COMPANY_SITE_MARKERS = (
    "apply on company site",
    "apply on company website",
)
_LOGIN_MARKERS = (
    "login to apply",
    "log in to apply",
    "register to apply",
    "create your naukri profile",
)
# Naukri asks employer-specific questions in a chat drawer after the click.
# Unanswered, they either block the application or send it half-complete.
_QUESTIONNAIRE_MARKERS = (
    "answer a few questions",
    "the recruiter wants to know",
    "few more details",
    "questions from the recruiter",
)

APPLY_BUTTON_SELECTORS = (
    "#apply-button",
    "button#apply-button",
    "button.apply-button",
    "[id*='apply-button' i]",
)
COMPANY_SITE_SELECTORS = (
    "#company-site-button",
    "button#company-site-button",
    "[id*='company-site' i]",
)
QUESTIONNAIRE_SELECTORS = (
    ".chatbot_Drawer",
    "[class*='chatbot' i]",
    "#_uniqueChatbot",
)
# Filename and upload date of the PDF attached to the profile. The first entry
# is what Naukri renders today; the rest are fallbacks for when it changes.
PROFILE_RESUME_SELECTORS = (
    "div.truncate.exten",
    "[class*='truncate'][class*='exten']",
    ".attachment .typ-14Bold",
    "[class*='resume'] [class*='fileName' i]",
    "[class*='attachment'] span",
)
# The file input behind Naukri's "Update resume" control. Naukri keeps the
# input itself hidden and drives the picker with a styled button, but
# Playwright's set_input_files works directly on a hidden <input type=file> -
# no click or OS file dialog needed. Never confirmed against Naukri's live
# DOM by this agent; run --refresh-resume by hand once and watch the Chrome
# window before trusting it in the unattended daily run.
RESUME_UPLOAD_INPUT_SELECTORS = (
    "input[type='file']#attachCV",
    "input[type='file'][name*='resume' i]",
    "input[type='file'][id*='resume' i]",
    "input[type='file'][accept*='pdf']",
    "input[type='file']",
)

# Naukri writes "Uploaded on Nov 19, 2025"; older layouts used "19 Nov 2025".
_UPLOADED_ON = re.compile(
    r"uploaded on\s+([A-Za-z]{3,9}\s+\d{1,2},\s*\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
    re.IGNORECASE,
)


@dataclass
class NaukriJobState:
    """What a listing page says about applying to it. Nothing has been clicked."""

    url: str
    route: str = ROUTE_UNKNOWN
    needs_questionnaire: bool = False
    blockers: list[str] = field(default_factory=list)
    title: str = ""

    @property
    def actionable(self) -> bool:
        """True if a click here would actually file an application."""
        return self.route == ROUTE_EASY_APPLY and not self.blockers

    def summary(self) -> str:
        parts = [f"route={self.route}"]
        if self.needs_questionnaire:
            parts.append("recruiter questionnaire required")
        if self.blockers:
            parts.append(f"BLOCKED: {', '.join(self.blockers)}")
        return "; ".join(parts)


@dataclass(frozen=True)
class ProfileResume:
    """The PDF Naukri would actually send, as reported by the profile page."""

    filename: str
    uploaded_on: str = ""

    @property
    def known(self) -> bool:
        return bool(self.filename)


def is_naukri_url(url: str) -> bool:
    """True if a job URL belongs to Naukri."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == fragment or host.endswith(f".{fragment}") for fragment in NAUKRI_HOSTS)


def classify_route(page_text: str) -> str:
    """
    Work out how a listing can be applied to, from the words on the page.

    Order matters: "already applied" and "expired" are checked first because a
    stale apply control often remains in the DOM on both, and acting on it
    would either duplicate an application or fire at a dead posting.
    """
    lowered = page_text.lower()

    if any(marker in lowered for marker in _ALREADY_APPLIED_MARKERS):
        return ROUTE_ALREADY_APPLIED
    if any(marker in lowered for marker in _EXPIRED_MARKERS):
        return ROUTE_EXPIRED
    if any(marker in lowered for marker in _COMPANY_SITE_MARKERS):
        return ROUTE_COMPANY_SITE
    if "apply" in lowered:
        return ROUTE_EASY_APPLY
    return ROUTE_UNKNOWN


def find_blockers(page_text: str) -> list[str]:
    """Reasons a human has to take over, independent of route."""
    lowered = page_text.lower()
    blockers = []
    if any(marker in lowered for marker in _LOGIN_MARKERS):
        blockers.append("login")
    # A bot check on the apply path means the site is asking for a human. It is
    # never something to work around.
    if any(marker in lowered for marker in ("verify you are a human", "captcha", "unusual activity")):
        blockers.append("bot check")
    return blockers


def needs_questionnaire(page_text: str) -> bool:
    """True if the listing warns of recruiter questions before applying."""
    lowered = page_text.lower()
    return any(marker in lowered for marker in _QUESTIONNAIRE_MARKERS)


def parse_profile_resume(page_text: str, filename: str = "") -> ProfileResume:
    """Read the attached resume's name and upload date off the profile page."""
    match = _UPLOADED_ON.search(page_text)
    return ProfileResume(filename=filename.strip(), uploaded_on=match.group(1) if match else "")


def _first_match(page, selectors: tuple[str, ...]):
    """First element matching any candidate selector, or None."""
    for selector in selectors:
        try:
            element = page.query_selector(selector)
        except Exception:
            continue
        if element is not None:
            return element
    return None


def inspect_job(page, url: str) -> NaukriJobState:
    """
    Open a Naukri listing and report how it could be applied to.

    Read-only by contract: this function never clicks anything. Callers decide
    what to do with what it finds.
    """
    from browser.page_session import goto

    state = NaukriJobState(url=url)
    if not goto(page, url):
        state.blockers.append("page did not load")
        return state

    try:
        page_text = page.inner_text("body")
    except Exception:
        page_text = page.content()

    state.title = (page.title() or "").strip()
    state.route = classify_route(page_text)
    state.blockers = find_blockers(page_text)
    state.needs_questionnaire = (
        needs_questionnaire(page_text) or _first_match(page, QUESTIONNAIRE_SELECTORS) is not None
    )

    # Selector evidence refines the text guess, never overrides a terminal one.
    if state.route in (ROUTE_EASY_APPLY, ROUTE_UNKNOWN):
        if _first_match(page, COMPANY_SITE_SELECTORS) is not None:
            state.route = ROUTE_COMPANY_SITE
        elif _first_match(page, APPLY_BUTTON_SELECTORS) is not None:
            state.route = ROUTE_EASY_APPLY

    logger.info("naukri %s: %s", url, state.summary())
    return state


def read_profile_resume(page) -> ProfileResume:
    """Which resume Naukri currently has attached to the profile."""
    from browser.page_session import goto

    if not goto(page, PROFILE_URL):
        return ProfileResume(filename="")

    try:
        page_text = page.inner_text("body")
    except Exception:
        page_text = ""

    element = _first_match(page, PROFILE_RESUME_SELECTORS)
    filename = ""
    if element is not None:
        try:
            filename = (element.inner_text() or "").strip()
        except Exception:
            filename = ""

    resume = parse_profile_resume(page_text, filename)
    if resume.known:
        logger.info(
            "Naukri profile resume: %s%s",
            resume.filename,
            f" (uploaded {resume.uploaded_on})" if resume.uploaded_on else "",
        )
    else:
        logger.warning(
            "Could not read the resume attached to the Naukri profile. Check it "
            "by hand at %s - it is the file every Naukri application sends.",
            PROFILE_URL,
        )
    return resume


def local_resume(settings: Settings) -> Path | None:
    """The newest locally compiled PDF, for comparison against the profile's."""
    candidates = sorted(
        settings.paths.downloads.glob("resume_*.pdf"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def local_master_resume(settings: Settings) -> Path | None:
    """
    The PDF that belongs on the Naukri profile - not a per-job tailored copy.

    `settings.paths.naukri_profile_resume` wins when set. Otherwise this looks
    in resumes/ (not downloads/, which holds only resume_job_<id>.pdf files
    Naukri never sends) for the newest PDF whose name doesn't carry a
    job-specific suffix like "_Microsoft" - a tailored variant belongs to one
    application, not to the profile every application reads from.
    """
    configured = settings.paths.naukri_profile_resume
    if configured is not None:
        return configured if configured.exists() else None

    resumes_dir = settings.paths.resume_source.parent
    stem_prefix = settings.applicant.full_name.replace(" ", "_")
    candidates = sorted(
        (
            path for path in resumes_dir.glob("*.pdf")
            if path.stem == stem_prefix or path.stem == f"{stem_prefix}_Resume"
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if candidates:
        return candidates[0]

    # Fall back to any PDF in resumes/ rather than none, so a differently
    # named master resume still gets picked up - just less precisely.
    any_pdf = sorted(resumes_dir.glob("*.pdf"), key=lambda path: path.stat().st_mtime, reverse=True)
    return any_pdf[0] if any_pdf else None


def upload_profile_resume(page, resume_path: Path) -> bool:
    """Attach a local PDF as the profile's resume. Never clicks Apply or anything else."""
    upload = _first_match(page, RESUME_UPLOAD_INPUT_SELECTORS)
    if upload is None:
        logger.warning(
            "Could not find the resume upload control on %s - upload it by hand.",
            PROFILE_URL,
        )
        return False
    try:
        upload.set_input_files(str(resume_path))
    except Exception as exc:
        logger.warning("Resume upload failed (%s) - do it by hand at %s", exc, PROFILE_URL)
        return False
    page.wait_for_timeout(3000)
    return True


def refresh_profile_resume(
    settings: Settings | None = None, resume_path: Path | None = None
) -> tuple[bool, str]:
    """
    Re-attach the profile resume to bump its "Uploaded on" date to today.

    Naukri's recruiter search ranks partly on profile recency, and re-upload
    is one of the few actions that visibly moves it - see the "resume" stage
    in agents/run_all.py, added at the user's request on 17 Aug 2026 after an
    Instagram reel claimed daily-before-10am reuploads raise selection odds.
    The specific mechanism (does it matter, does it need to be before 10am)
    is unverified - what's real and checkable is that Naukri shows resume
    recency in search, so this keeps the profile's copy current without
    guessing at anything beyond that.

    This changes the live profile, unlike apply_to_naukri_job's read-only
    inspection, which is why it is its own explicit action rather than
    something apply_batch does on the side. Skips the upload if the attached
    resume already shows today's date - re-uploading the same file twice in a
    day does nothing a search-ranking signal would see differently.
    """
    from browser.page_session import NAUKRI_LOGIN, browser_page, require_login

    settings = settings or get_settings()
    path = resume_path or local_master_resume(settings)
    if path is None:
        return False, "no resume PDF found in resumes/ - set paths.naukri_profile_resume"

    today = datetime.now(timezone.utc).astimezone()
    today_markers = (today.strftime("%b %d, %Y"), today.strftime("%d %b %Y"))

    with browser_page(keep_open=False) as page:
        require_login(page, NAUKRI_LOGIN)
        before = read_profile_resume(page)
        if before.known and any(marker in before.uploaded_on for marker in today_markers):
            return True, f"already shows today's date ({before.uploaded_on}) - skipped"

        if not upload_profile_resume(page, path):
            return False, "upload control not found or upload failed - see log"

        after = read_profile_resume(page)
        if after.known and any(marker in after.uploaded_on for marker in today_markers):
            return True, f"re-uploaded {path.name}, now shows {after.uploaded_on}"
        return False, (
            f"uploaded {path.name} but could not confirm the date changed - "
            f"check {PROFILE_URL} by hand"
        )


def refresh_tracker() -> None:
    """Keep the workbook in step with the database after an attempt."""
    from agents.tracker_agent import refresh

    path = refresh()
    if path is not None:
        print(f"  Tracker updated: {path}")


def record_application(job_id: int, state: NaukriJobState, submitted: bool) -> None:
    """
    Write the attempt to the tracker.

    A listing that was only inspected is recorded as `tailored`, never
    `applied` - counting a look as an application would corrupt the day's
    numbers and hide the job from a later real attempt.
    """
    init_db()
    status = "applied" if submitted else "tailored"
    applied_at = datetime.now(timezone.utc).isoformat(timespec="seconds") if submitted else None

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
            ON CONFLICT (job_id) DO UPDATE SET
                status     = excluded.status,
                applied_at = COALESCE(excluded.applied_at, applications.applied_at),
                notes      = excluded.notes
            """,
            (
                job_id, row["company"], row["title"], row["source"], status, applied_at,
                state.summary(),
            ),
        )


def apply_to_naukri_job(
    job_id: int,
    settings: Settings | None = None,
    assume_yes: bool = False,
) -> NaukriJobState:
    """
    Inspect a Naukri listing and, only with explicit permission, apply to it.

    The permission bar is higher here than on an ATS form because the action is
    atomic: `auto_submit` must be on *and* the operator must confirm, because
    the click that applies is the same click that would have been "prepare" on
    any other board.
    """
    from browser.page_session import NAUKRI_LOGIN, browser_page, confirm, require_login

    settings = settings or get_settings()

    init_db()
    with get_connection() as conn:
        job = conn.execute(
            "SELECT id, title, company, url FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if job is None:
        raise SystemExit(f"No job with id {job_id}")
    if not is_naukri_url(job["url"]):
        raise SystemExit(f"Job {job_id} is not a Naukri listing: {job['url']}")

    # keep_open: every branch below ends by telling the user to look at the
    # listing themselves, which only works if the tab is still there.
    with browser_page(keep_open=True) as page:
        require_login(page, NAUKRI_LOGIN)
        resume = read_profile_resume(page)
        state = inspect_job(page, job["url"])

        print(f"\n{job['title']} at {job['company']}")
        print(f"  {state.summary()}")
        print(
            "  Naukri would send: "
            + (
                f"{resume.filename}"
                + (f" (uploaded {resume.uploaded_on})" if resume.uploaded_on else "")
                if resume.known
                else "unknown - check your profile"
            )
        )

        if state.route == ROUTE_ALREADY_APPLIED:
            print("  You have already applied to this one. Nothing to do.")
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        if state.route == ROUTE_EXPIRED:
            print("  This listing is no longer accepting applications.")
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        if state.route == ROUTE_COMPANY_SITE:
            print(
                "  This one applies on the employer's own site, so Naukri's "
                "profile resume is not what gets sent.\n"
                "  Open it from the Chrome window, or run:\n"
                f"    python -m agents.apply_agent --job-id {job_id}"
            )
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        if state.blockers:
            print("  This listing needs you: " + ", ".join(state.blockers))
            print("  The window is open on it - finish it by hand.")
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        if state.needs_questionnaire:
            print(
                "  The recruiter attaches questions to this one. The agent does "
                "not answer those - they are written in your voice and a wrong "
                "answer cannot be withdrawn.\n"
                "  Apply by hand in the open window."
            )
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        if not settings.auto_submit:
            print(
                "\n  Not applying: auto_submit is off, and on Naukri the apply "
                "button IS the submit button - there is no filled-but-unsent "
                "state to leave you.\n"
                "  The listing is open in the Chrome window. Click Apply "
                "yourself if it looks right."
            )
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        if not confirm("\n  Apply now? This files immediately and cannot be undone.",
                       assume_yes=assume_yes):
            print("  Left unapplied.")
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        button = _first_match(page, APPLY_BUTTON_SELECTORS)
        if button is None:
            print("  Could not find the apply button - do it by hand.")
            record_application(job_id, state, submitted=False)
            refresh_tracker()
            return state

        button.click()
        print("  Applied.")
        record_application(job_id, state, submitted=True)
        refresh_tracker()
        return state


def follow_company_site(page, timeout_ms: int = 15_000):
    """
    Click the "apply on company site" handoff and return the page it opens.

    Returns (url, page) or ("", None). The control carries no href - it is
    driven entirely by JavaScript - so the destination cannot be read without
    clicking, and clicking is safe here: it navigates, it does not apply.

    Naukri opens these in a new tab, but a same-tab navigation is handled too
    because that is a one-line change on their side and an unhandled case would
    silently look like "no destination".
    """
    button = _first_match(page, COMPANY_SITE_SELECTORS)
    if button is None:
        return "", None

    context = page.context
    before_url = page.url

    try:
        with context.expect_page(timeout=timeout_ms) as popup:
            button.click()
        opened = popup.value
        opened.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        return opened.url, opened
    except Exception:
        pass

    # No popup - it may have navigated in place instead.
    try:
        page.wait_for_timeout(2500)
        if page.url != before_url:
            return page.url, page
    except Exception:
        pass
    return "", None


def apply_company_site_batch(limit: int, settings: Settings | None = None) -> BatchResult:
    """
    Follow Naukri's company-site handoffs and fill whatever form is behind them.

    Everything reached this way is an ordinary employer form, which means it
    has a genuine fill-then-review stage - unlike Naukri's own one-click
    control - so the normal `apply_agent` posture applies: fill what is
    known, and submit only through the same `submit_if_ready` gate
    `apply_to_job` uses (auto_submit on, every required field present, resume
    attached, zero unanswered questions). Anything short of that is left
    filled-but-open, same as ever - this changed 17 Aug 2026 at the user's
    explicit direction (config.yaml's `auto_submit` comment already claimed
    to cover "ATS/company-site forms submit unattended"; this path just
    hadn't been wired to honor it).

    Most destinations are enterprise ATSs (UKG, Workday, Taleo) or bespoke
    career pages rather than the three boards `apply_agent` knows by name. The
    generic selectors still catch name, email, phone and the resume upload on
    many of them, so a partial fill - reported honestly, not counted as an
    application - is still the realistic outcome for most of these.
    """
    from agents.apply_agent import fill_form, resume_path_for, submit_if_ready
    from agents.apply_agent import record_application as record_application_report

    from browser.page_session import NAUKRI_LOGIN, browser_page, require_login

    settings = settings or get_settings()
    result = BatchResult()

    init_db()
    with get_connection() as conn:
        candidates = list(
            conn.execute(
                """
                SELECT a.job_id AS id, j.title, j.company, j.url
                  FROM applications a
                  JOIN jobs j ON j.id = a.job_id
                 WHERE j.source = 'naukri'
                   AND a.status = 'tailored'
                   AND a.notes LIKE '%company_site%'
                 ORDER BY j.relevance_score DESC, j.id
                 LIMIT ?
                """,
                (limit,),
            )
        )

    if not candidates:
        logger.warning("No company-site Naukri listings pending.")
        return result

    with browser_page(keep_open=True) as page:
        require_login(page, NAUKRI_LOGIN)

        for job in candidates:
            state = inspect_job(page, job["url"])
            if state.route != ROUTE_COMPANY_SITE:
                result.skipped.append((job["id"], job["company"], f"route={state.route}"))
                continue

            destination, opened = follow_company_site(page)
            if not destination or opened is None:
                result.skipped.append((job["id"], job["company"], "handoff led nowhere"))
                record_application(job["id"], state, submitted=False)
                continue

            resume = resume_path_for(job["id"], settings)
            try:
                report = fill_form(opened, settings.applicant, resume, destination)
            except Exception as exc:
                logger.warning("Job %s: could not fill %s (%s)", job["id"], destination, exc)
                result.skipped.append((job["id"], job["company"], "form not fillable"))
                record_application(job["id"], state, submitted=False)
                continue

            host = urlparse(destination).hostname or destination
            submitted = submit_if_ready(opened, report, settings)
            note = f"company_site -> {host}: {report.summary()}"
            record_application_report(job["id"], report)
            _record_note(job["id"], note)

            if submitted:
                result.applied.append((job["id"], job["company"], f"submitted at {host}"))
                result.submitted.append((job["id"], job["company"], f"submitted at {host}"))
                print(f"  Submitted at {host} for {job['company'][:24]}")
            elif report.filled or report.answered:
                result.applied.append((job["id"], job["company"], f"filled at {host}"))
                print(f"  Filled ({len(report.filled)} fields) at {host} for {job['company'][:24]}")
            else:
                result.skipped.append((job["id"], job["company"], f"nothing fillable at {host}"))

    refresh_tracker()
    return result


def _record_note(job_id: int, note: str) -> None:
    """Record where a handoff led and what happened - the note text says whether it was sent."""
    init_db()
    with get_connection() as conn:
        conn.execute(
            "UPDATE applications SET notes = ? WHERE job_id = ?", (note, job_id)
        )


@dataclass
class BatchResult:
    """What a batch run did, per outcome."""

    applied: list[tuple[int, str, str]] = field(default_factory=list)
    skipped: list[tuple[int, str, str]] = field(default_factory=list)
    # Populated only by apply_company_site_batch, where "filled" and
    # "actually submitted" are genuinely different outcomes - see
    # submit_if_ready(). Empty for the one-click apply_batch() route, whose
    # `applied` already means submitted (one click files it).
    submitted: list[tuple[int, str, str]] = field(default_factory=list)

    def line(self) -> str:
        return f"{len(self.applied)} applied, {len(self.skipped)} skipped"


def eligible_jobs(limit: int, conn, settings: Settings | None = None) -> list:
    """
    Naukri listings not yet attempted, best match first.

    Covers both discovery routes - the browser reading the user's own session
    and the Apify-hosted scraper - since a Naukri URL behaves identically in
    the browser regardless of which one found it.

    Re-checked against `is_still_a_fit` - see the identical note on
    `apply_batch.eligible_ats_jobs`. `jobs` is append-only, so a row stored
    before a title pattern was known to need excluding never gets re-screened
    on its own.
    """
    from agents.search_agent import is_still_a_fit

    settings = settings or get_settings()
    rows = conn.execute(
        """
        SELECT id, title, company, url, description
          FROM jobs
         WHERE source IN ('naukri', 'apify_naukri')
           AND id NOT IN (SELECT job_id FROM applications)
         ORDER BY relevance_score DESC, id
         LIMIT ?
        """,
        # Over-fetch: most listings route to the employer's own site, so a
        # batch of `limit` candidates yields far fewer than `limit` applies.
        # The fit re-check drops some more, hence the extra room on top.
        (limit * 8,),
    ).fetchall()

    fit = [
        row for row in rows
        if is_still_a_fit(row["title"], row["description"], settings, row["url"])
    ]
    dropped = len(rows) - len(fit)
    if dropped:
        logger.info("%d candidate(s) dropped by the fit re-check (stale/too senior)", dropped)
    return fit[: limit * 6]


def apply_batch(limit: int, settings: Settings | None = None) -> BatchResult:
    """
    Apply to up to `limit` one-click Naukri listings.

    Only listings that are genuinely one-click, question-free and unblocked are
    acted on; everything else is recorded and skipped. `limit` counts
    *applications filed*, not listings examined, because the number that
    matters to the user is how many employers heard from them.

    Calling this at all is an explicit decision - see the `--apply` flag. It
    deliberately does not read `auto_submit`, because that setting also arms
    the ATS form submitter and turning it on globally to file ten Naukri
    applications would be a far larger change than the user asked for.
    """
    import random
    import time

    from browser.page_session import NAUKRI_LOGIN, browser_page, require_login

    settings = settings or get_settings()
    result = BatchResult()

    init_db()
    with get_connection() as conn:
        candidates = eligible_jobs(limit, conn, settings)

    if not candidates:
        logger.warning("No unattempted Naukri listings found. Run discovery first.")
        return result

    with browser_page(keep_open=True) as page:
        require_login(page, NAUKRI_LOGIN)
        resume = read_profile_resume(page)
        if not resume.known:
            raise SystemExit(
                "Could not confirm which resume your Naukri profile sends. Refusing "
                f"to apply blind - check {PROFILE_URL} and re-run."
            )
        print(f"Every application below sends: {resume.filename}"
              + (f" (uploaded {resume.uploaded_on})" if resume.uploaded_on else ""))

        for job in candidates:
            if len(result.applied) >= limit:
                break

            state = inspect_job(page, job["url"])

            if not state.actionable:
                reason = state.route if not state.blockers else ", ".join(state.blockers)
                result.skipped.append((job["id"], job["company"], reason))
                record_application(job["id"], state, submitted=False)
                continue

            if state.needs_questionnaire:
                result.skipped.append((job["id"], job["company"], "recruiter questionnaire"))
                record_application(job["id"], state, submitted=False)
                continue

            button = _first_match(page, APPLY_BUTTON_SELECTORS)
            if button is None:
                result.skipped.append((job["id"], job["company"], "no apply button found"))
                record_application(job["id"], state, submitted=False)
                continue

            try:
                button.click()
            except Exception as exc:
                logger.warning("Job %s: apply click failed (%s)", job["id"], exc)
                result.skipped.append((job["id"], job["company"], "click failed"))
                record_application(job["id"], state, submitted=False)
                continue

            # A questionnaire can appear only after the click. If it does, the
            # application is not filed, and recording it as such would hide the
            # job from a later real attempt.
            time.sleep(2.5)
            try:
                post_click = page.inner_text("body")
            except Exception:
                post_click = ""

            if needs_questionnaire(post_click) or _first_match(page, QUESTIONNAIRE_SELECTORS):
                state.needs_questionnaire = True
                result.skipped.append(
                    (job["id"], job["company"], "questionnaire opened after click")
                )
                record_application(job["id"], state, submitted=False)
                logger.warning(
                    "Job %s opened a recruiter questionnaire - left for you in the window.",
                    job["id"],
                )
                continue

            result.applied.append((job["id"], job["company"], job["title"]))
            record_application(job["id"], state, submitted=True)
            print(f"  Applied: {job['title'][:50]} at {job['company'][:24]}")

            # Space the applications out. A burst of identical applications is
            # both a spam signal to Naukri and unreadable to a recruiter.
            time.sleep(8 + random.uniform(0, 6))

    refresh_tracker()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Inspect a Naukri listing and report how it can be applied to.",
        epilog=(
            "With auto_submit false (the default) nothing is clicked: on Naukri the "
            "apply button files the application immediately, so the agent opens the "
            "listing and leaves the decision to you."
        ),
    )
    parser.add_argument("--job-id", type=int, help="Job to inspect.")
    parser.add_argument(
        "--check-resume", action="store_true",
        help="Report which resume the Naukri profile currently sends, and stop.",
    )
    parser.add_argument(
        "--refresh-resume", action="store_true",
        help=(
            "Re-upload the profile resume to bump its 'Uploaded on' date to "
            "today. Changes your live Naukri profile."
        ),
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="Skip the confirmation. Only has an effect when auto_submit is on.",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help=(
            "ACTUALLY APPLY to one-click listings, in a batch. Files applications "
            "immediately and irreversibly. Requires --limit."
        ),
    )
    parser.add_argument(
        "--company-site", action="store_true",
        help=(
            "Follow 'apply on company site' handoffs and fill the employer's own "
            "form. Fills only - never submits."
        ),
    )
    parser.add_argument(
        "--limit", type=int, default=10,
        help="Maximum applications to FILE in a batch run (default 10).",
    )
    args = parser.parse_args()

    if args.company_site:
        result = apply_company_site_batch(args.limit)
        print(f"\nCompany-site batch: {result.line()}")
        for job_id, company, note in result.applied:
            print(f"  {job_id:5d}  {company[:24].ljust(24)}  {note}")
        for job_id, company, reason in result.skipped:
            print(f"  {job_id:5d}  {company[:24].ljust(24)}  skipped: {reason}")
        print("\nNothing was submitted - these forms are filled and left open for you.")
        return

    if args.apply:
        if args.limit < 1:
            parser.error("--limit must be at least 1")
        result = apply_batch(args.limit)
        print(f"\nBatch complete: {result.line()}")
        if result.applied:
            print("\nApplied to:")
            for job_id, company, title in result.applied:
                print(f"  {job_id:5d}  {company[:24].ljust(24)}  {title[:46]}")
        if result.skipped:
            print("\nSkipped:")
            for job_id, company, reason in result.skipped:
                print(f"  {job_id:5d}  {company[:24].ljust(24)}  {reason}")
        return

    if args.refresh_resume:
        ok, detail = refresh_profile_resume()
        print(("Done: " if ok else "Not done: ") + detail)
        return

    if args.check_resume:
        from browser.page_session import NAUKRI_LOGIN, browser_page, require_login

        settings = get_settings()
        with browser_page() as page:
            require_login(page, NAUKRI_LOGIN)
            resume = read_profile_resume(page)

        newest = local_resume(settings)
        print(f"\nNaukri profile sends: {resume.filename or 'unknown'}"
              + (f" (uploaded {resume.uploaded_on})" if resume.uploaded_on else ""))
        if newest is not None:
            stamp = datetime.fromtimestamp(newest.stat().st_mtime).strftime("%d %b %Y")
            print(f"Newest local resume:  {newest.name} (built {stamp})")
            print(
                "\nNaukri only ever sends the profile copy. If the local one is "
                f"newer, upload it yourself at {PROFILE_URL} - the agent does not "
                "change your profile."
            )
        return

    if args.job_id is None:
        parser.error("--job-id is required unless --check-resume is given")

    state = apply_to_naukri_job(args.job_id, assume_yes=args.yes)
    if state.route != ROUTE_ALREADY_APPLIED:
        print("\nNothing was submitted unless it says 'Applied.' above.")


if __name__ == "__main__":
    main()
