"""
Application submission: fill the form, stop before the button.

The default posture is assistive, not autonomous. `auto_submit` is false in
config, which means the agent fills every field it can identify, attaches the
tailored PDF, and then hands the browser to you with the form ready and the
submit button untouched. That is not timidity - it is the only version of this
that is safe to run at volume:

- **A wrong answer is permanent.** An ATS keeps one application per person per
  role. A mis-filled sponsorship or notice-period answer cannot be taken back,
  and it is read by a human who will not ask what happened.
- **Forms ask things config cannot know.** "Why do you want to work here",
  salary expectations, per-company custom questions. The agent fills what it
  has and leaves the rest visibly blank rather than inventing an answer in the
  user's voice.
- **Some walls should not be climbed.** A CAPTCHA, an account-creation step, or
  a login prompt means the site is asking for a human. The agent stops and says
  so; it does not attempt to solve or bypass any of them.

Field identification uses several strategies per field because ATS markup
varies by tenant: an id, a name attribute, a label association, and a
placeholder. Whichever hits first wins, and a field that matches nothing is
reported rather than silently skipped.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from config.logger import get_logger
from config.settings import ApplicantSettings, Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Host fragments that identify which ATS is rendering the form.
ATS_HOSTS = {
    "greenhouse": ("greenhouse.io", "boards.greenhouse.io", "job-boards.greenhouse.io"),
    "lever": ("lever.co", "jobs.lever.co"),
    "ashby": ("ashbyhq.com", "jobs.ashbyhq.com"),
    "linkedin": ("linkedin.com",),
    # Naukri is recognised but deliberately not form-filled here: its apply
    # control submits on the first click, so it has no fill-then-review stage.
    # `apply_to_job` hands these to agents/apply_naukri.py instead.
    "naukri": ("naukri.com",),
    # Recognised so fill_form can stop immediately with an honest reason,
    # never so it can be filled. Confirmed live on 18 Aug 2026 (ModMed's
    # tenant): Workday's "Apply Manually" flow is fixed at 6 steps, and step 1
    # is always Create Account/Sign In - a password field, not optional,
    # not company-specific. Every *.myworkdayjobs.com posting hits the same
    # wall, so this is a host-pattern rule rather than something worth
    # re-discovering per tenant by clicking through and hitting the account
    # creation prohibition each time.
    "workday": ("myworkdayjobs.com",),
}

# Anything here means a human is required. The agent stops rather than
# attempting to satisfy it.
BLOCKER_PATTERNS = {
    "captcha": (
        "captcha", "recaptcha", "hcaptcha", "i'm not a robot", "im not a robot",
        "verify you are human", "security check",
    ),
    "account creation": (
        "create an account", "create your account", "sign up to apply",
        "register to continue", "set a password",
    ),
    "login": ("sign in to apply", "log in to continue", "please sign in"),
}

# Per-field selector candidates, tried in order. Different ATS tenants render
# the same logical field with different markup, so each field carries several
# ways of being found rather than one brittle selector.
FIELD_SELECTORS: dict[str, tuple[str, ...]] = {
    "full_name": (
        "input#name", "input[name='name']", "input[autocomplete='name']",
        "input[id*='full_name' i]", "input[name*='fullname' i]",
        "input[name='_systemfield_name']",  # Ashby
    ),
    "first_name": (
        "input#first_name", "input[name='first_name']", "input[autocomplete='given-name']",
        "input[id*='firstname' i]",
    ),
    "last_name": (
        "input#last_name", "input[name='last_name']", "input[autocomplete='family-name']",
        "input[id*='lastname' i]",
    ),
    "email": (
        "input#email", "input[type='email']", "input[name='email']",
        "input[autocomplete='email']",
        "input[name='_systemfield_email']",  # Ashby
    ),
    "phone": (
        "input#phone", "input[type='tel']", "input[name='phone']",
        "input[autocomplete='tel']",
        "input[name='_systemfield_phone']",  # Ashby
    ),
    "location": (
        "input#location", "input[name*='location' i]", "input[id*='city' i]",
    ),
    "linkedin": (
        "input[name*='linkedin' i]", "input[id*='linkedin' i]",
        "input[placeholder*='linkedin' i]",
        "input[name='urls[LinkedIn]']",  # Lever
    ),
    "github": (
        "input[name*='github' i]", "input[id*='github' i]",
        "input[placeholder*='github' i]",
        "input[name='urls[GitHub]']",  # Lever
    ),
    "portfolio": (
        "input[name*='website' i]", "input[name*='portfolio' i]", "input[id*='website' i]",
    ),
}

RESUME_SELECTORS = (
    "input[type='file'][name*='resume' i]",
    "input[type='file'][id*='resume' i]",
    "input[type='file'][accept*='pdf']",
    "input[type='file']",
)


@dataclass
class FillReport:
    """What the agent managed to do with a form."""

    url: str
    ats: str
    filled: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    resume_attached: bool = False
    submitted: bool = False
    answered: dict[str, str] = field(default_factory=dict)
    unanswered: list[str] = field(default_factory=list)
    # A question in `unanswered` that also has a past answer from
    # agents/qa_bank.py sitting nearby, waiting on your review. Never
    # promoted into `answered` on its own - see answer_questions().
    suggested: dict[str, str] = field(default_factory=dict)

    @property
    def ready_to_submit(self) -> bool:
        """
        A form is submittable only with no blockers, an email, a resume, and
        every question answered.

        `unanswered` used to be excluded from this check - a form could carry
        six required questions with no configured answer and still count as
        ready, because nothing here looked at that list. Caught live on 11
        Aug 2026 when a Lever form with "Current company" (marked required)
        left blank went on to attempt a submit click anyway, timing out
        against the site's own client-side validation instead of being
        stopped here where it belongs.
        """
        return (
            not self.blockers
            and not self.unanswered
            and "email" in self.filled
            and self.resume_attached
        )

    def summary(self) -> str:
        parts = [f"{len(self.filled)} field(s) filled"]
        if self.answered:
            parts.append(f"{len(self.answered)} question(s) answered")
        if self.resume_attached:
            parts.append("resume attached")
        if self.skipped:
            parts.append(f"{len(self.skipped)} not found")
        if self.unanswered:
            parts.append(f"{len(self.unanswered)} question(s) LEFT FOR YOU")
        if self.suggested:
            parts.append(f"{len(self.suggested)} with a past answer to reuse")
        if self.blockers:
            parts.append(f"BLOCKED: {', '.join(self.blockers)}")
        return "; ".join(parts)


def detect_ats(url: str) -> str:
    """Which ATS a job URL belongs to, or 'unknown' for a company's own form."""
    host = (urlparse(url).hostname or "").lower()
    for name, fragments in ATS_HOSTS.items():
        if any(host == fragment or host.endswith(f".{fragment}") for fragment in fragments):
            return name
    return "unknown"


def _find_greenhouse_embed_frame(page):
    """
    The Greenhouse embed widget's iframe, if this page has one.

    Companies routinely host Greenhouse's "apply" widget on their own careers
    page (highradius.com, stripe.com/jobs/...) rather than linking out to
    boards.greenhouse.io. `detect_ats` is host-based and correctly can't see
    that from the URL alone, but the fields are real - they just live inside
    an iframe whose own URL is on greenhouse.io. Found by walking the page's
    frames rather than a single selector, since the iframe's DOM position
    varies by how the company embedded the snippet.
    """
    try:
        frames = page.frames
    except Exception:
        return None
    for frame in frames:
        try:
            host = (urlparse(frame.url).hostname or "").lower()
        except Exception:
            continue
        if host == "greenhouse.io" or host.endswith(".greenhouse.io"):
            return frame
    return None


def console_safe(text: str) -> str:
    """
    Make site-supplied text printable on whatever encoding the console has.

    Form labels come from the page, not from us: Lever marks required fields
    with U+2731 and a Windows cp1252 console cannot encode it. Printing the
    report is the last step before the run is recorded, so an encoding error
    there loses the whole attempt over a decorative glyph.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


def application_url(url: str, ats: str | None = None) -> str:
    """
    The URL of the actual form, which is not always the URL of the posting.

    Greenhouse renders the form on the job page itself, but Lever and Ashby
    serve a description page and keep the form one path segment deeper. Opening
    the description and reporting "0 fields filled" looks like a selector
    problem and is really a navigation one, so the suffix is applied here
    rather than being discovered again per board.
    """
    ats = ats or detect_ats(url)
    # The two boards spell it differently, and the wrong one 404s rather than
    # failing softly, so they are listed explicitly instead of sharing a guess.
    suffix = {"lever": "apply", "ashby": "application"}.get(ats)
    if suffix is None:
        return url

    trimmed = url.split("?", 1)[0].rstrip("/")
    if trimmed.endswith("/apply") or trimmed.endswith("/application"):
        return url
    return f"{trimmed}/{suffix}"


def find_blockers(page_text: str) -> list[str]:
    """Reasons the agent must hand control back to the user."""
    lowered = page_text.lower()
    return sorted(
        name for name, patterns in BLOCKER_PATTERNS.items()
        if any(pattern in lowered for pattern in patterns)
    )


def split_name(full_name: str) -> tuple[str, str]:
    """Split a full name for forms that ask for the two halves separately."""
    parts = full_name.split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def field_values(applicant: ApplicantSettings) -> dict[str, str]:
    """Map the configured profile onto the form fields the agent knows about."""
    first, last = split_name(applicant.full_name)
    values = {
        "full_name": applicant.full_name,
        "first_name": first,
        "last_name": last,
        "email": applicant.email,
        "phone": applicant.phone,
        "location": applicant.location,
        "linkedin": applicant.linkedin,
        "github": applicant.github,
        "portfolio": applicant.portfolio,
    }
    return {name: value for name, value in values.items() if value.strip()}


def resume_path_for(job_id: int, settings: Settings) -> Path | None:
    """The tailored PDF for a job, if one has been compiled."""
    candidate = settings.paths.downloads / f"resume_job_{job_id}.pdf"
    if candidate.exists():
        return candidate
    fallback = settings.paths.downloads / "resume_main.pdf"
    return fallback if fallback.exists() else None


def fill_form(page, applicant: ApplicantSettings, resume: Path | None, url: str) -> FillReport:
    """
    Fill every field the agent can identify. Never clicks submit.

    Submission is a separate, explicit decision made by the caller, so this
    function can be run against any form without the risk of it going out.
    """
    report = FillReport(url=url, ats=detect_ats(url))

    if report.ats == "workday":
        report.blockers = ["account creation"]
        logger.info("%s: Workday - Apply Manually always starts with account creation, stopping", url)
        return report

    # Greenhouse's embeddable widget puts the real form in an iframe on the
    # company's own domain (e.g. highradius.com, stripe.com) - detect_ats()
    # correctly calls that host "unknown", and every selector below then
    # queries the outer marketing page, which has no form fields at all.
    # `target` is where every query below actually runs: the embed's frame
    # when there is one, the top-level page otherwise. Frame and Page expose
    # the same query_selector(_all)/inner_text methods, so nothing past this
    # point needs to know which one it got.
    target = page
    if report.ats == "unknown":
        embed_frame = _find_greenhouse_embed_frame(page)
        if embed_frame is not None:
            report.ats = "greenhouse"
            target = embed_frame
            logger.info("%s: Greenhouse embed widget found, filling inside its iframe", url)

    try:
        page_text = target.inner_text("body")
    except Exception:
        try:
            page_text = page.content()
        except Exception:
            page_text = ""

    report.blockers = find_blockers(page_text)
    if report.blockers:
        logger.warning("%s: %s - stopping", url, ", ".join(report.blockers))
        return report

    # Forms ask for either a single name field or a split pair, never both.
    values = field_values(applicant)
    has_split = _first_match(target, FIELD_SELECTORS["first_name"]) is not None
    if has_split:
        values.pop("full_name", None)
    else:
        values.pop("first_name", None)
        values.pop("last_name", None)

    for name, value in values.items():
        element = _first_match(target, FIELD_SELECTORS.get(name, ()))
        if element is None:
            report.skipped.append(name)
            continue
        try:
            element.fill(value)
            report.filled[name] = value
        except Exception as exc:
            logger.debug("Could not fill %s (%s)", name, exc)
            report.skipped.append(name)

    report.answered, report.unanswered, report.suggested = answer_questions(target, applicant)

    if resume is not None:
        upload = _first_match(target, RESUME_SELECTORS)
        if upload is not None:
            try:
                upload.set_input_files(str(resume))
                report.resume_attached = True
            except Exception as exc:
                logger.warning("Could not attach resume (%s)", exc)
        else:
            logger.warning("No file input found on %s", url)

    logger.info("%s (%s): %s", url, report.ats, report.summary())
    return report


# How a control announces which question it belongs to. Tried in order: an
# explicit label, a wrapping label, the field group's label/legend, then ARIA.
_LABEL_JS = """
el => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  if (el.id) {
    const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    if (l && clean(l.innerText)) return clean(l.innerText);
  }
  const worn = el.closest('label');
  if (worn && clean(worn.innerText)) return clean(worn.innerText);
  let node = el.parentElement;
  for (let hops = 0; node && hops < 4; hops++, node = node.parentElement) {
    const lab = node.querySelector('label, legend, .label');
    if (lab && clean(lab.innerText)) return clean(lab.innerText);
  }
  return clean(el.getAttribute('aria-label')) || clean(el.name) || '';
}
"""

# Options that mean "this does not apply to me". Used only when the configured
# answer is absent AND one of these is genuinely on offer - never invented.
_NOT_APPLICABLE = ("not applicable", "n/a", "na", "none", "no", "prefer not to say")


def _label_of(element) -> str:
    """The question text a control belongs to, as the page presents it."""
    try:
        return element.evaluate(_LABEL_JS) or ""
    except Exception:
        return ""


def _option_matching(options: list[str], wanted: str) -> str:
    """
    The option text closest to a wanted answer, or "" if none is close enough.

    Exact match first, then prefix, then substring - a dropdown is committing
    the user to a statement, so a loose match is worse than leaving it blank.
    """
    wanted = wanted.strip().lower()
    if not wanted:
        return ""

    real = [option for option in options if option.strip() and not _is_placeholder(option)]
    for test in (
        lambda option: option.strip().lower() == wanted,
        lambda option: option.strip().lower().startswith(wanted),
        lambda option: wanted in option.strip().lower(),
    ):
        hit = next((option for option in real if test(option)), "")
        if hit:
            return hit
    return ""


def _is_placeholder(option: str) -> bool:
    """True for the 'Select...' entry that is not a real answer."""
    return option.strip().lower() in ("", "select...", "select", "-- select --", "choose")


def answer_questions(
    page, applicant: ApplicantSettings
) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """
    Fill the custom questions a tenant bolts onto its form.

    Returns (answered, unanswered, suggested). A question with no configured
    answer is left untouched and reported: these are statements made in the
    user's voice about salary, certification and availability, and the agent
    guessing at them is the single most expensive thing it could do.

    `suggested` is a step short of that: a free-text question with no config
    answer is checked against agents/qa_bank.py, a bank of essay-style
    answers the user has written by hand before ("tell us about a time
    you..."). A close-enough match is surfaced there for review, never moved
    into `answered` - reusing a past essay answer is still a personal
    statement, and the same "written in your voice or not at all" rule that
    keeps config from auto-filling one applies to reusing one, too. The field
    stays in `unanswered` so the form never reads as ready_to_submit on the
    strength of a suggestion nobody has looked at.
    """
    from .qa_bank import find_similar

    answered: dict[str, str] = {}
    unanswered: list[str] = []
    suggested: dict[str, str] = {}

    try:
        controls = page.query_selector_all("select, textarea, input[type='text'], input[type='number']")
    except Exception:
        return answered, unanswered, suggested

    for control in controls:
        try:
            if not control.is_visible() or not control.is_enabled():
                continue
            # Anything already carrying a value was filled by the name/email
            # pass or by the browser; do not overwrite it.
            if (control.input_value() or "").strip():
                continue
        except Exception:
            continue

        question = _label_of(control)
        if not question:
            continue

        # Off-limits questions skip even the "not applicable" fallback: picking
        # an option is still answering, and these are not ours to answer.
        if applicant.is_off_limits(question):
            unanswered.append(question)
            continue

        wanted = applicant.answer_for(question)
        tag = (control.evaluate("el => el.tagName") or "").lower()

        if tag == "select":
            options = control.evaluate(
                "el => Array.from(el.options).map(o => o.textContent.trim())"
            ) or []
            choice = _option_matching(options, wanted) if wanted else ""
            if not choice and not wanted:
                # No configured answer. Only pick something if the form itself
                # offers a "does not apply" option - otherwise leave it blank.
                choice = next(
                    (
                        option for option in options
                        if option.strip().lower() in _NOT_APPLICABLE
                    ),
                    "",
                )
            if not choice:
                unanswered.append(question)
                continue
            try:
                control.select_option(label=choice)
                answered[question] = choice
            except Exception:
                unanswered.append(question)
            continue

        if not wanted:
            unanswered.append(question)
            # Only textarea/free-text fields go through the bank - a short
            # input[type='text'] is more often a form's "current title" or
            # "referral name" field than an essay, and qa_bank exists for the
            # narrative ones. Matched against the same normalized-similarity
            # check qa_bank.find_similar uses, so wording differences between
            # companies ("tell us about a time..." vs "share an example of
            # ...") don't stop a real match.
            if tag == "textarea":
                match = find_similar(question)
                if match:
                    suggested[question] = match.answer
            continue
        try:
            control.fill(wanted)
            answered[question] = wanted
        except Exception:
            unanswered.append(question)

    _answer_radio_groups(page, applicant, answered, unanswered)
    _fill_history(page, applicant, answered, unanswered)
    return answered, unanswered, suggested


# Which history field a question label refers to. Employment and education
# reuse the same words ("Start date year"), so the section is tracked by
# position instead of guessed per field.
_EMPLOYMENT_FIELDS = {
    "company name": "company",
    "title": "title",
    "start date month": "start_month",
    "start date year": "start_year",
    "end date month": "end_month",
    "end date year": "end_year",
}
_EDUCATION_FIELDS = {
    "school": "school",
    "degree": "degree",
    "discipline": "discipline",
    "start date year": "start_year",
    "end date year": "end_year",
    "start year": "start_year",
    "end year": "end_year",
}


def _fill_history(page, applicant, answered: dict, unanswered: list) -> None:
    """
    Fill the repeating Employment and Education blocks.

    These share label text, so the section is decided by DOM order: everything
    after "Company name" is employment until "School" appears. Only the first
    entry of each is filled - adding rows means driving an "Add another" button
    per tenant, and a half-driven repeater is worse than one clean row the user
    extends themselves.
    """
    if not applicant.employment and not applicant.education:
        return

    job = applicant.employment[0] if applicant.employment else {}
    school = applicant.education[0] if applicant.education else {}

    try:
        controls = page.query_selector_all("select, input[type='text'], input[type='number']")
    except Exception:
        return

    section = None
    for control in controls:
        try:
            if not control.is_visible() or (control.input_value() or "").strip():
                continue
        except Exception:
            continue

        question = _label_of(control).lower().rstrip("*: ").strip()
        if not question:
            continue

        if "company name" in question:
            section = "employment"
        elif question.startswith("school"):
            section = "education"

        table, entry = (
            (_EMPLOYMENT_FIELDS, job) if section == "employment"
            else (_EDUCATION_FIELDS, school) if section == "education"
            else ({}, {})
        )
        key = next((field_key for text, field_key in table.items() if text in question), "")
        value = entry.get(key, "") if key else ""
        if not value:
            continue

        try:
            tag = (control.evaluate("el => el.tagName") or "").lower()
            if tag == "select":
                options = control.evaluate(
                    "el => Array.from(el.options).map(o => o.textContent.trim())"
                ) or []
                choice = _option_matching(options, value)
                if not choice:
                    continue
                control.select_option(label=choice)
                answered[f"{section}: {question}"] = choice
            else:
                control.fill(value)
                answered[f"{section}: {question}"] = value
            # The first pass logged this label as unanswered before we got to
            # it. Match on the same normalisation used above, or the report
            # tells the user to fill in fields that are already filled.
            for logged in list(unanswered):
                if logged.lower().rstrip("*: ").strip() == question:
                    unanswered.remove(logged)
        except Exception:
            continue


def _answer_radio_groups(page, applicant, answered: dict, unanswered: list) -> None:
    """Pick radio options (proficiency scales and yes/no rows) by their label."""
    try:
        radios = page.query_selector_all("input[type='radio']")
    except Exception:
        return

    seen_groups: set[str] = set()
    for radio in radios:
        try:
            group = radio.evaluate("el => el.name") or ""
            if not group or group in seen_groups:
                continue
            options = page.query_selector_all(f"input[type='radio'][name='{group}']")
            question = _label_of(options[0]) if options else ""
            # The group's own label is usually a parent of the first option.
            group_question = radio.evaluate(
                """el => {
                     const f = el.closest('fieldset');
                     const l = f && f.querySelector('legend, label');
                     return l ? l.innerText.replace(/\\s+/g,' ').trim() : '';
                   }"""
            ) or question
            wanted = applicant.answer_for(group_question)
            if not wanted:
                unanswered.append(group_question or group)
                seen_groups.add(group)
                continue

            for option in options:
                if _option_matching([_label_of(option)], wanted):
                    option.check()
                    answered[group_question] = wanted
                    break
            else:
                unanswered.append(group_question or group)
            seen_groups.add(group)
        except Exception:
            continue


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


def submit_if_ready(page, report: FillReport, settings: Settings, assume_yes: bool = True) -> bool:
    """
    Click the submit button when the form is genuinely ready, subject to auto_submit.

    Factored out of apply_to_job() so any caller that fills a form on an
    already-open page - not just the job_id-driven flow there - gets the
    exact same readiness gate rather than a second, possibly looser copy of
    it. `report.submitted` is set in place; the return value is only a
    convenience for callers that want a plain bool.
    """
    from browser.page_session import confirm

    if not settings.auto_submit or not report.ready_to_submit:
        return False
    if not confirm("\n  Submit this application?", assume_yes=assume_yes):
        return False

    submit = _first_match(page, (
        "button[type='submit']", "input[type='submit']", "button#submit_app",
    ))
    if submit is None:
        return False
    submit.click()
    report.submitted = True
    return True


def refresh_tracker() -> None:
    """Keep the workbook in step with the database after an attempt."""
    from agents.tracker_agent import refresh

    path = refresh()
    if path is not None:
        print(f"  Tracker updated: {path}")


def record_application(job_id: int, report: FillReport) -> None:
    """
    Write the attempt to the tracker.

    Status distinguishes a submitted application from a prepared one, because
    a form left open for review is not an application and must not be counted
    against the day's target or block a later retry.
    """
    init_db()
    status = "applied" if report.submitted else "tailored"
    applied_at = datetime.now(timezone.utc).isoformat(timespec="seconds") if report.submitted else None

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
                report.summary(),
            ),
        )


def apply_to_job(job_id: int, settings: Settings | None = None, assume_yes: bool = False) -> FillReport:
    """Open a job's application form, fill it, and stop unless told to submit."""
    from browser.page_session import browser_page, goto

    settings = settings or get_settings()
    missing = settings.applicant.missing_required()
    if missing:
        raise SystemExit(
            f"Cannot apply: {', '.join(missing)} not set under `applicant:` in config/config.yaml"
        )

    init_db()
    with get_connection() as conn:
        job = conn.execute(
            "SELECT id, title, company, url FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if job is None:
        raise SystemExit(f"No job with id {job_id}")

    # Naukri has no fill-then-review stage - one click files the application -
    # so it gets its own, more conservative path rather than this form filler.
    if detect_ats(job["url"]) == "naukri":
        from agents.apply_naukri import apply_to_naukri_job

        state = apply_to_naukri_job(job_id, settings=settings, assume_yes=assume_yes)
        report = FillReport(url=job["url"], ats="naukri")
        report.blockers = list(state.blockers)
        return report

    resume = resume_path_for(job_id, settings)
    if resume is None:
        logger.warning(
            "No compiled resume for job %d. Build one first:\n"
            "  python -m agents.tailor_agent --job-id %d\n"
            "  python -m agents.compile_agent --tex output/main_job_%d.tex --slug job_%d",
            job_id, job_id, job_id, job_id,
        )

    # keep_open: the whole point of this agent is to hand back a filled form.
    # Closing the tab would throw away every field it just entered.
    with browser_page(keep_open=True) as page:
        form_url = application_url(job["url"])
        if not goto(page, form_url):
            raise SystemExit(f"Could not open {form_url}")

        report = fill_form(page, settings.applicant, resume, form_url)

        print(console_safe(f"\n{job['title']} at {job['company']}"))
        print(f"  {report.summary()}")
        if report.skipped:
            print(f"  Left blank: {', '.join(report.skipped)}")
        if report.answered:
            print("\n  Answered from config:")
            for question, value in report.answered.items():
                print(console_safe(f"    - {question[:70]} -> {value}"))
        if report.unanswered:
            print("\n  YOU must answer these - the agent will not guess:")
            for question in report.unanswered:
                print(console_safe(f"    - {question[:78]}"))
                if question in report.suggested:
                    print(console_safe(
                        f"      -> past answer on file (review before reusing): "
                        f"{report.suggested[question][:100]}"
                    ))

        if report.blockers:
            print("\n  This form needs you: " + ", ".join(report.blockers))
            print("  The browser window is open on it - finish it by hand.")
            record_application(job_id, report)
            refresh_tracker()
            return report

        if not settings.auto_submit:
            print("\n  Form filled and left open for review (auto_submit is off).")
            print("  Check every field, then submit it yourself in the Chrome window.")
            record_application(job_id, report)
            refresh_tracker()
            return report

        if not report.ready_to_submit:
            print("\n  Not submitting: the form is incomplete.")
            record_application(job_id, report)
            refresh_tracker()
            return report

        if submit_if_ready(page, report, settings, assume_yes=assume_yes):
            print("  Submitted.")
        else:
            print("  Left unsubmitted.")

        record_application(job_id, report)
        refresh_tracker()
        return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fill a job application form in the logged-in Chrome window.",
        epilog=(
            "With auto_submit false (the default) the agent fills the form and stops, "
            "leaving it open for you to check and submit."
        ),
    )
    parser.add_argument("--job-id", type=int, required=True, help="Job to apply to.")
    parser.add_argument(
        "--yes", action="store_true",
        help="Skip the submit confirmation. Only has an effect when auto_submit is on.",
    )
    args = parser.parse_args()

    report = apply_to_job(args.job_id, assume_yes=args.yes)
    if not report.submitted:
        print("\nNothing was submitted. That is the default - review and send it yourself.")


if __name__ == "__main__":
    main()
