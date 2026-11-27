"""
Centralized application configuration.

Loads:
- Secrets from `.env` (API keys, email credentials) — never committed.
- Non-secret settings from `config/config.yaml` (search filters, paths,
  feature toggles) — holds your details, so gitignored.

Every other module should import `get_settings()` rather than reading
os.environ or config.yaml directly, so there is exactly one source of
truth for configuration across the whole agent.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_YAML_PATH = PROJECT_ROOT / "config" / "config.yaml"


@dataclass(frozen=True)
class BrowserSettings:
    """
    How the agent drives the logged-in Chrome window.

    The pacing fields are rate limiting, not concealment. Reading a board
    slower than a person would is the only lever here that is both effective
    and honest; nothing in this project tries to look like something it isn't.
    """

    chrome_debug_port: int
    user_data_dir: Path
    headless: bool
    navigation_delay_seconds: float
    navigation_jitter_seconds: float
    between_queries_seconds: float
    scroll_rounds: int


@dataclass(frozen=True)
class PathSettings:
    database: Path
    downloads: Path
    output: Path
    logs: Path
    resume_source: Path
    # The PDF that belongs on the Naukri profile itself - distinct from
    # resume_source (the .tex) and from downloads/resume_job_*.pdf (per-job
    # tailored copies Naukri never sends anyway). None means "not configured";
    # callers fall back to auto-detecting it in resumes/.
    naukri_profile_resume: Path | None = None


@dataclass(frozen=True)
class BrowserSearchSettings:
    """Query set for the boards read through the logged-in browser."""

    enabled: bool
    max_results_per_query: int
    roles: list[str]
    locations: list[str]


@dataclass(frozen=True)
class JobSearchSettings:
    roles: list[str]
    locations: list[str]  # ordered by preference; earlier entries rank higher
    experience_level: str
    max_years_required: int
    remote_preference: str
    sources: list[str]
    ats_companies: dict[str, list[str]]
    browser_search: BrowserSearchSettings
    country: str = "in"   # ISO 3166-1 alpha-2, for boards that need one


@dataclass(frozen=True)
class LLMSettings:
    model: str
    max_tokens: int
    # auto | cli | api | manual. 'auto' prefers the Claude CLI, which runs on a
    # Claude Pro subscription and needs no API key.
    backend: str


@dataclass(frozen=True)
class ResumeSettings:
    max_pages: int


@dataclass(frozen=True)
class DailyGoalSettings:
    applications: int
    outreach: int
    warn_below: int
    outreach_hard_ceiling: int
    min_seconds_between_emails: int
    follow_up_after_days: int = 5   # 0 disables follow-ups


@dataclass(frozen=True)
class AutoSendSettings:
    """Which messages may go out without a human confirming each one."""

    enabled: bool
    min_confidence: float
    allowed_sources: list[str]
    max_per_run: int


@dataclass(frozen=True)
class QuestionAnswer:
    """A stock answer to a custom form question, matched on the question text."""

    match: str   # lowercased substring of the question
    value: str

    def matches(self, question: str) -> bool:
        return self.match in question.lower()


@dataclass(frozen=True)
class ApplicantSettings:
    """What goes into application forms. Never credentials or ID numbers."""

    full_name: str
    email: str
    phone: str
    location: str
    linkedin: str
    github: str
    portfolio: str
    work_authorization: str
    requires_sponsorship: bool
    notice_period: str
    answers: tuple[QuestionAnswer, ...] = ()
    never_answer: tuple[str, ...] = ()
    employment: tuple[dict[str, str], ...] = ()
    education: tuple[dict[str, str], ...] = ()

    def is_off_limits(self, question: str) -> bool:
        """True for questions the agent must leave to the user, always."""
        lowered = question.lower()
        return any(pattern in lowered for pattern in self.never_answer)

    def answer_for(self, question: str) -> str:
        """
        The configured answer to a question, or "" if there isn't one.

        The never-answer list wins over every rule below it: substring matching
        is confidently wrong on questions that merely share a word with one the
        user did answer, and those are exactly the sensitive ones.

        Otherwise first match wins, so config order is the precedence order. An
        empty result means "leave the field alone and report it" - never guess.
        """
        if self.is_off_limits(question):
            return ""
        for answer in self.answers:
            if answer.matches(question):
                return answer.value
        return ""

    def missing_required(self) -> list[str]:
        """Fields an application cannot sensibly be submitted without."""
        required = {"full_name": self.full_name, "email": self.email, "phone": self.phone}
        return sorted(name for name, value in required.items() if not value.strip())


@dataclass(frozen=True)
class SecondaryEmailSettings:
    """
    A second account, used only to check whether an address is alive.

    It never carries the job search: it sends a fixed, generic deliverability
    ping (see `outreach_agent.VERIFICATION_SUBJECT`), never the tailored
    pitch - the user's explicit instruction, 11 Aug 2026. Real outreach always
    goes through `primary`; this account exists so a risky tier of contacts
    (a compiled directory of unknown age) can be checked before ever being
    told about the job search, without spending that check against the
    account recruiters reply to. `configured` is derived from whether
    credentials are actually present rather than a separate yaml flag, so the
    two can never drift out of sync - a yaml toggle set to true with no
    password in .env would otherwise fail at send time instead of at startup.
    """

    smtp_host: str
    smtp_port: int
    from_name: str
    reply_to: str
    smtp_user: str = ""       # from .env: EMAIL_SMTP_USER_SECONDARY
    smtp_password: str = ""   # from .env: EMAIL_SMTP_PASSWORD_SECONDARY

    @property
    def configured(self) -> bool:
        return bool(self.smtp_user and self.smtp_password)


@dataclass(frozen=True)
class EmailSettings:
    """Transport settings only. The username and password come from .env."""

    smtp_host: str
    smtp_port: int
    from_name: str
    reply_to: str
    attach_resume: bool
    secondary: SecondaryEmailSettings
    # Contact source -> 'secondary' marks a source as needing a deliverability
    # check before it ever receives real outreach; anything else is checked
    # by nothing and is immediately eligible. This table does NOT say which
    # account sends the real message - see account_for(). It only says which
    # sources `needs_verification()` first.
    source_routing: dict[str, str] = field(default_factory=dict)

    def account_for(self, source: str) -> str:
        """
        Which account sends real outreach. Always `primary`.

        Earlier this routed risky-source contacts' real pitch through
        `secondary` too, on the theory that isolating the bounce risk also
        isolated the reputation risk. The user corrected that on 11 Aug 2026:
        `secondary` must never advertise the job search, under any
        circumstance - only `primary` ever sends the tailored message. The
        parameter stays for callers that pass a source through, but the
        answer no longer depends on it.
        """
        return "primary"

    def needs_verification(self, source: str) -> bool:
        """
        True if a contact from this source must pass a `secondary` ping
        before `primary` is allowed to draft it real outreach.

        False whenever no secondary account is configured - a verification
        gate pointing at credentials that don't exist must not silently make
        a contact permanently undraftable.
        """
        if not self.secondary.configured:
            return False
        return self.source_routing.get((source or "").strip().lower(), "primary") == "secondary"


@dataclass(frozen=True)
class RecruiterSettings:
    respect_robots_txt: bool
    max_pages_per_company: int
    domain_tlds: list[str]
    careers_paths: list[str]
    generic_aliases: list[str]
    company_domains: dict[str, str]  # lowercased company name -> known domain


@dataclass(frozen=True)
class VerificationSettings:
    """
    How to ask whether a mailbox actually exists.

    Configuration-driven because every verification service does the same job
    and differs only in a URL and a field name, and because the alternative -
    a hardcoded function per vendor - puts a code change between the user and
    a working check. `backend: none` is the default and means DNS only.

    The API key is read from .env, never from config.yaml.
    """

    backend: str                       # none | smtp | api
    endpoint: str                      # URL template with {email} and {key}
    status_field: str                  # dotted path to the verdict in the JSON response
    deliverable_values: tuple[str, ...]
    undeliverable_values: tuple[str, ...]
    catch_all_values: tuple[str, ...]
    timeout: float
    api_key: str = ""                  # from .env: EMAIL_VERIFY_API_KEY


@dataclass(frozen=True)
class Settings:
    auto_submit: bool
    linkedin_auto_submit: bool
    paths: PathSettings
    browser: BrowserSettings
    job_search: JobSearchSettings
    llm: LLMSettings
    resume: ResumeSettings
    daily_goals: DailyGoalSettings
    recruiter: RecruiterSettings
    email: EmailSettings
    applicant: ApplicantSettings
    auto_send: AutoSendSettings
    verification: VerificationSettings

    # Secrets, loaded from .env
    anthropic_api_key: str
    email_smtp_user: str
    email_smtp_password: str
    apify_api_token: str


def _resolve_path(value: str) -> Path:
    """Resolve a config path relative to the project root, unless it's already absolute."""
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


def load_settings() -> Settings:
    """Load and validate configuration from .env + config.yaml. Prefer get_settings() elsewhere."""
    load_dotenv(PROJECT_ROOT / ".env")

    if not CONFIG_YAML_PATH.exists():
        raise FileNotFoundError(
            f"Missing config file: {CONFIG_YAML_PATH}. "
            "Copy config/config.example.yaml to config/config.yaml and fill in your details."
        )

    with open(CONFIG_YAML_PATH, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    paths_raw = raw.get("paths", {})
    browser_raw = raw.get("browser", {})
    job_search_raw = raw.get("job_search", {})
    app_raw = raw.get("app", {})
    resume_raw = raw.get("resume", {})
    llm_raw = raw.get("llm", {})
    goals_raw = raw.get("daily_goals", {})
    recruiter_raw = raw.get("recruiter", {})
    browser_search_raw = job_search_raw.get("browser_search", {})
    email_raw = raw.get("email", {})
    secondary_raw = email_raw.get("secondary", {})
    applicant_raw = raw.get("applicant", {})
    auto_send_raw = (raw.get("outreach") or {}).get("auto_send", {})
    verification_raw = raw.get("verification", {})

    return Settings(
        auto_submit=bool(app_raw.get("auto_submit", False)),
        linkedin_auto_submit=bool(app_raw.get("linkedin_auto_submit", False)),
        paths=PathSettings(
            database=_resolve_path(paths_raw.get("database", "database/job_agent.db")),
            downloads=_resolve_path(paths_raw.get("downloads", "downloads")),
            output=_resolve_path(paths_raw.get("output", "output")),
            logs=_resolve_path(paths_raw.get("logs", "logs")),
            resume_source=_resolve_path(paths_raw.get("resume_source", "resumes/main.tex")),
            naukri_profile_resume=(
                _resolve_path(paths_raw["naukri_profile_resume"])
                if paths_raw.get("naukri_profile_resume")
                else None
            ),
        ),
        browser=BrowserSettings(
            chrome_debug_port=int(browser_raw.get("chrome_debug_port", 9222)),
            user_data_dir=_resolve_path(
                browser_raw.get("user_data_dir", "chrome-automation-profile")
            ),
            headless=bool(browser_raw.get("headless", False)),
            navigation_delay_seconds=float(browser_raw.get("navigation_delay_seconds", 6.0)),
            navigation_jitter_seconds=float(browser_raw.get("navigation_jitter_seconds", 3.0)),
            between_queries_seconds=float(browser_raw.get("between_queries_seconds", 25.0)),
            scroll_rounds=int(browser_raw.get("scroll_rounds", 2)),
        ),
        job_search=JobSearchSettings(
            roles=list(job_search_raw.get("roles", [])),
            locations=list(job_search_raw.get("locations", [])),
            experience_level=str(job_search_raw.get("experience_level", "")),
            max_years_required=int(job_search_raw.get("max_years_required", 2)),
            remote_preference=str(job_search_raw.get("remote_preference", "any")),
            sources=list(job_search_raw.get("sources", [])),
            country=str(job_search_raw.get("country", "in")).strip().lower(),
            ats_companies={
                platform: list(companies)
                for platform, companies in (job_search_raw.get("ats_companies") or {}).items()
            },
            browser_search=BrowserSearchSettings(
                enabled=bool(browser_search_raw.get("enabled", True)),
                max_results_per_query=int(browser_search_raw.get("max_results_per_query", 25)),
                roles=list(browser_search_raw.get("roles", [])),
                locations=list(browser_search_raw.get("locations", [])),
            ),
        ),
        llm=LLMSettings(
            model=str(llm_raw.get("model", "claude-sonnet-5")),
            max_tokens=int(llm_raw.get("max_tokens", 16000)),
            backend=str(llm_raw.get("backend", "auto")),
        ),
        resume=ResumeSettings(
            max_pages=int(resume_raw.get("max_pages", 1)),
        ),
        daily_goals=DailyGoalSettings(
            applications=int(goals_raw.get("applications", 10)),
            outreach=int(goals_raw.get("outreach", 30)),
            warn_below=int(goals_raw.get("warn_below", 15)),
            outreach_hard_ceiling=int(goals_raw.get("outreach_hard_ceiling", 40)),
            min_seconds_between_emails=int(goals_raw.get("min_seconds_between_emails", 90)),
            follow_up_after_days=int(goals_raw.get("follow_up_after_days", 5)),
        ),
        recruiter=RecruiterSettings(
            respect_robots_txt=bool(recruiter_raw.get("respect_robots_txt", True)),
            max_pages_per_company=int(recruiter_raw.get("max_pages_per_company", 6)),
            domain_tlds=list(recruiter_raw.get("domain_tlds", ["com", "io", "ai", "in", "co"])),
            careers_paths=list(
                recruiter_raw.get("careers_paths", ["/", "/careers", "/contact"])
            ),
            generic_aliases=list(
                recruiter_raw.get("generic_aliases", ["careers", "hr", "jobs"])
            ),
            company_domains={
                str(company).lower(): str(domain)
                for company, domain in (recruiter_raw.get("company_domains") or {}).items()
            },
        ),
        email=EmailSettings(
            smtp_host=str(email_raw.get("smtp_host", "smtp.gmail.com")),
            smtp_port=int(email_raw.get("smtp_port", 587)),
            from_name=str(email_raw.get("from_name", "")),
            reply_to=str(email_raw.get("reply_to", "")),
            attach_resume=bool(email_raw.get("attach_resume", True)),
            secondary=SecondaryEmailSettings(
                smtp_host=str(secondary_raw.get("smtp_host", email_raw.get("smtp_host", "smtp.gmail.com"))),
                smtp_port=int(secondary_raw.get("smtp_port", email_raw.get("smtp_port", 587))),
                from_name=str(secondary_raw.get("from_name", email_raw.get("from_name", ""))),
                reply_to=str(secondary_raw.get("reply_to", "")),
                smtp_user=os.environ.get("EMAIL_SMTP_USER_SECONDARY", ""),
                smtp_password=os.environ.get("EMAIL_SMTP_PASSWORD_SECONDARY", ""),
            ),
            source_routing={
                str(source).strip().lower(): str(account).strip().lower()
                for source, account in (email_raw.get("source_routing") or {}).items()
            },
        ),
        applicant=ApplicantSettings(
            full_name=str(applicant_raw.get("full_name", "")),
            email=str(applicant_raw.get("email", "")),
            phone=str(applicant_raw.get("phone", "")),
            location=str(applicant_raw.get("location", "")),
            linkedin=str(applicant_raw.get("linkedin", "")),
            github=str(applicant_raw.get("github", "")),
            portfolio=str(applicant_raw.get("portfolio", "")),
            work_authorization=str(applicant_raw.get("work_authorization", "")),
            requires_sponsorship=bool(applicant_raw.get("requires_sponsorship", False)),
            notice_period=str(applicant_raw.get("notice_period", "")),
            answers=tuple(
                QuestionAnswer(match=str(item.get("match", "")).lower(), value=str(item.get("value", "")))
                for item in (applicant_raw.get("answers") or [])
                if item.get("match")
            ),
            never_answer=tuple(
                str(pattern).lower() for pattern in (applicant_raw.get("never_answer") or [])
            ),
            employment=tuple(
                {str(k): str(v) for k, v in entry.items()}
                for entry in (applicant_raw.get("employment") or [])
            ),
            education=tuple(
                {str(k): str(v) for k, v in entry.items()}
                for entry in (applicant_raw.get("education") or [])
            ),
        ),
        auto_send=AutoSendSettings(
            enabled=bool(auto_send_raw.get("enabled", False)),
            min_confidence=float(auto_send_raw.get("min_confidence", 0.85)),
            allowed_sources=list(
                auto_send_raw.get("allowed_sources", ["job_description", "company_site"])
            ),
            max_per_run=int(auto_send_raw.get("max_per_run", 10)),
        ),
        verification=VerificationSettings(
            backend=str(verification_raw.get("backend", "none")).lower(),
            endpoint=str(verification_raw.get("endpoint", "")),
            status_field=str(verification_raw.get("status_field", "status")),
            deliverable_values=tuple(
                str(v).lower() for v in verification_raw.get("deliverable_values", ["valid", "deliverable"])
            ),
            undeliverable_values=tuple(
                str(v).lower() for v in verification_raw.get(
                    "undeliverable_values", ["invalid", "undeliverable"]
                )
            ),
            catch_all_values=tuple(
                str(v).lower() for v in verification_raw.get(
                    "catch_all_values", ["catch_all", "accept_all", "unknown"]
                )
            ),
            timeout=float(verification_raw.get("timeout", 20.0)),
            api_key=os.environ.get("EMAIL_VERIFY_API_KEY", ""),
        ),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        email_smtp_user=os.environ.get("EMAIL_SMTP_USER", ""),
        email_smtp_password=os.environ.get("EMAIL_SMTP_PASSWORD", ""),
        apify_api_token=os.environ.get("APIFY_API_TOKEN", ""),
    )


_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the cached Settings singleton, loading it on first access."""
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings
