"""
Hiring-contact discovery: find who to cold-email at a company.

This is the stage the outreach-first strategy hangs off. Applications go into
ATS queues and get filtered by keyword screens; a mail to a real hiring inbox
does not. But that only works if the address is real, so the job here is to
find addresses that actually exist rather than to manufacture plausible ones.

Where contacts come from, and where they deliberately don't
-----------------------------------------------------------
Only addresses the company has itself published, ranked by how deliberately it
published them:

1. `job_description` - an address written into the posting ("mail your CV to
   ..."). Highest confidence: the company put it there to be written to.
2. `company_site`    - mailto: links and addresses on its own careers/contact
   pages. Public, first-party, and intended for inbound contact.
3. `pattern`         - generic role aliases (careers@, hr@) at a *configured*
   domain. A guess, marked unverified, and only ever a fallback when the
   company publishes nothing at all.

The recurring failure this guards against is attributing an address to a
company on weak evidence, because the cost is not a wasted send - it is mailing
a resume to a stranger. Two rules follow from it: aliases are only ever
constructed at a domain that was configured rather than guessed, and personal
addresses found in website body text are ignored (they are nearly always sample
data or a customer's address, unlike ones behind a real mailto: link).

What this never does is construct a *person's* address - the
firstname.lastname@company.com trick every scraping tool leans on. A role alias
is an org mailbox someone is paid to read; a guessed personal address is
private contact information reconstructed without consent, and getting it wrong
means mailing a stranger. That distinction, not scraping difficulty, is why
`pattern` is restricted to the generic alias list in config.

For the same reason there is no LinkedIn scraping here: pulling recruiter
profiles violates their terms and risks the account the search agent depends
on. Named contacts are recorded only when the company published the name
itself, next to the address.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

from .job_sources.base import REQUEST_TIMEOUT_SECONDS, USER_AGENT

logger = get_logger(__name__)

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Domain guessing burns one request per candidate per company, most of them
# dead ends, so probes get a tighter budget than a real page fetch.
DOMAIN_PROBE_TIMEOUT_SECONDS = 10

# Anchor text is captured alongside the address because a careers page that
# writes `<a href="mailto:...">Priya Nair</a>` is publishing the name too.
MAILTO_PATTERN = re.compile(
    r"""href=["']mailto:([^"'?>]+)[^>]*>([^<]{0,80})""", re.IGNORECASE
)

# Mailboxes that exist but are never read by a human, plus the placeholder
# addresses that litter template markup.
JUNK_LOCAL_PARTS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "bounce", "bounces",
    "postmaster", "mailer-daemon", "abuse", "unsubscribe", "webmaster",
    "example", "youremail", "your-email", "email", "name", "user", "username",
}
JUNK_DOMAINS = {
    "example.com", "example.org", "example.net", "domain.com", "email.com",
    "yourcompany.com", "company.com", "sentry.io", "sentry-cdn.com",
    "wordpress.org", "w3.org", "schema.org", "googleapis.com", "gstatic.com",
}
# `logo@2x.png` and friends match the email pattern; they are asset filenames.
ASSET_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".ico")

# Local parts that signal a hiring mailbox, and ones that signal the mail would
# land on the wrong desk. Neither is decisive - both only nudge the ranking.
HIRING_LOCAL_PARTS = {
    "career", "careers", "hr", "hiring", "job", "jobs", "recruit", "recruiter",
    "recruiting", "recruitment", "talent", "people", "peopleops", "joinus",
    "join", "work", "workwithus", "apply", "resume", "resumes", "cv", "campus",
    "internship", "internships", "freshers",
}
OFF_TOPIC_LOCAL_PARTS = {
    "sales", "support", "info", "press", "media", "marketing", "investors",
    "billing", "partnerships", "help", "hello", "enquiry", "enquiries",
    "inquiry", "contact", "admin", "office",
}

# Applied to anything scraped from a domain that was guessed rather than
# configured - the site names the company, which is evidence, not proof.
UNCONFIRMED_DOMAIN_PENALTY = 0.15

SOURCE_CONFIDENCE = {
    "job_description": 0.90,   # the company printed it in the posting
    "company_site": 0.75,      # published on its own site
    "pattern": 0.30,           # constructed, unverified
}

# Legal suffixes stripped before guessing a domain: "HighRadius Inc" is
# highradius.com, not highradiusinc.com.
LEGAL_SUFFIXES = (
    "private limited", "pvt ltd", "pvt. ltd.", "pvt", "limited", "ltd", "llp",
    "inc", "incorporated", "llc", "corp", "corporation", "gmbh", "plc", "bv",
)


@dataclass
class Contact:
    """
    One discovered address. Field names mirror the `contacts` table.

    `verified` is derived rather than stored on the instance so a pattern guess
    can never be relabelled as observed by assignment.
    """

    company: str
    email: str
    source: str
    source_url: str = ""
    name: str = ""
    title: str = ""
    confidence: float = 0.0
    job_id: int | None = None
    channel: str = "email"      # email | linkedin
    profile_url: str = ""       # set for LinkedIn contacts, which have no address
    discovered_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    @property
    def verified(self) -> bool:
        """True when the address was seen published, false for a constructed guess."""
        return self.source != "pattern"

    @property
    def handle(self) -> str:
        """Whatever this contact is actually reached at, whichever channel it uses."""
        return self.profile_url if self.channel == "linkedin" else self.email


# ---------- address extraction ----------

def is_usable_email(email: str) -> bool:
    """Filter out placeholders, no-reply boxes, and asset filenames that look like addresses."""
    email = email.strip().lower()
    if email.count("@") != 1 or not EMAIL_PATTERN.fullmatch(email):
        return False

    local, domain = email.split("@")
    if email.endswith(ASSET_SUFFIXES):
        return False
    if domain in JUNK_DOMAINS:
        return False
    if local in JUNK_LOCAL_PARTS:
        return False
    # `2x`, `3x` from retina asset names; no real mailbox is a bare digit+x.
    if re.fullmatch(r"\d+x?", local):
        return False
    return True


def looks_like_person_name(text: str) -> bool:
    """
    True for anchor text that reads as a name ("Priya Nair"), not a label ("Email us").

    Used only to record a name the company already published next to an
    address - never to construct one.
    """
    cleaned = " ".join(text.split())
    if not 1 < len(cleaned.split()) <= 4 or "@" in cleaned:
        return False
    return all(word[:1].isupper() and word.isalpha() for word in cleaned.split())


def is_person_shaped(email: str) -> bool:
    """
    True for firstname.lastname@ style addresses - an individual, not an org mailbox.

    Used to decide how much weight body text deserves, not to reject people
    outright: `hr.india@` and `campus.hiring@` are split the same way but name
    a function, so a known role word in either half means it is a team.
    """
    local = email.split("@")[0].lower()
    parts = [part for part in re.split(r"[._\-]", local) if part]
    if len(parts) < 2:
        return False
    if any(part in HIRING_LOCAL_PARTS or part in OFF_TOPIC_LOCAL_PARTS for part in parts):
        return False
    return all(part.isalpha() for part in parts)


@dataclass(frozen=True)
class FoundEmail:
    """An address seen in a page, with how it was published."""

    email: str
    via_mailto: bool
    name: str = ""


def find_emails(html_text: str) -> list[FoundEmail]:
    """
    Every usable address in a page, de-duplicated, mailto: links first.

    mailto: links lead because they are unambiguous - an address in body text
    might be an example or a customer's, but a mailto: is a channel the page
    is offering, and its anchor text sometimes names the person reading it.
    """
    found: list[FoundEmail] = []
    seen: set[str] = set()

    for raw, anchor in MAILTO_PATTERN.findall(html_text):
        email = unquote(raw).strip().lower()
        if not is_usable_email(email) or email in seen:
            continue
        text = " ".join(anchor.split())
        seen.add(email)
        found.append(
            FoundEmail(email, via_mailto=True, name=text if looks_like_person_name(text) else "")
        )

    for raw in EMAIL_PATTERN.findall(html_text):
        email = raw.strip().lower().rstrip(".,;:")
        if is_usable_email(email) and email not in seen:
            seen.add(email)
            found.append(FoundEmail(email, via_mailto=False))

    return found


def extract_emails(html_text: str, include_personal_from_body: bool = True) -> list[str]:
    """
    Usable addresses in a page, best-published first.

    `include_personal_from_body` is the difference between a job posting and a
    website. A posting is itself an invitation to write, so a named recruiter's
    address in its text is a real channel and the best contact on offer. A
    marketing or docs page is not: a firstname.lastname@ sitting in its body
    text is almost always sample data (an invoice mockup, an API example) or
    some customer's address, and mailing it reaches the wrong person. Personal
    addresses behind an actual mailto: link are kept either way - that is the
    company offering the channel.
    """
    return [
        found.email
        for found in find_emails(html_text)
        if include_personal_from_body or found.via_mailto or not is_person_shaped(found.email)
    ]


def extract_named_contacts(html_text: str) -> dict[str, str]:
    """Map address -> published name, for mailto: links whose anchor text is a name."""
    return {
        found.email: found.name
        for found in find_emails(html_text)
        if found.name
    }


# ---------- ranking ----------

def score_contact(email: str, source: str) -> float:
    """
    Confidence in [0, 1]: where it came from, adjusted by what the mailbox is for.

    The mailbox nudge is small but can outweigh the gap between the two
    observed sources, which is intended: a careers@ on the company's own site
    is a better target than a sales@ that happened to appear in a posting. The
    gap it can never close is against a guess - the weakest observed address
    (0.60) still outranks the strongest constructed one (0.40).
    """
    score = SOURCE_CONFIDENCE.get(source, 0.2)
    local = email.split("@")[0].lower()
    root = re.split(r"[._\-+]", local)[0]

    if local in HIRING_LOCAL_PARTS or root in HIRING_LOCAL_PARTS:
        score += 0.10
    elif local in OFF_TOPIC_LOCAL_PARTS or root in OFF_TOPIC_LOCAL_PARTS:
        score -= 0.15

    return round(max(0.0, min(score, 1.0)), 3)


def rank(contacts: list[Contact]) -> list[Contact]:
    """De-duplicate by address, keeping the highest-confidence origin, best first."""
    best: dict[str, Contact] = {}
    for contact in contacts:
        existing = best.get(contact.email)
        if existing is None or contact.confidence > existing.confidence:
            # Carry across a name the weaker duplicate happened to know.
            if existing is not None and existing.name and not contact.name:
                contact.name = existing.name
            best[contact.email] = contact
    return sorted(best.values(), key=lambda c: c.confidence, reverse=True)


# ---------- domain resolution ----------

def company_slug(company: str) -> str:
    """'HighRadius Inc.' -> 'highradius'. The basis for a domain guess."""
    name = re.sub(r"[^a-z0-9 ]+", " ", company.lower()).strip()
    for suffix in LEGAL_SUFFIXES:
        if name.endswith(f" {suffix}"):
            name = name[: -len(suffix)].strip()
    return re.sub(r"\s+", "", name)


def domain_candidates(company: str, settings: Settings) -> list[str]:
    """Configured domain first (if any), then slug + each configured TLD."""
    candidates: list[str] = []
    known = settings.recruiter.company_domains.get(company.strip().lower())
    if known:
        candidates.append(known.lower())

    slug = company_slug(company)
    if slug:
        candidates.extend(
            f"{slug}.{tld}" for tld in settings.recruiter.domain_tlds
            if f"{slug}.{tld}" not in candidates
        )
    return candidates


@dataclass(frozen=True)
class ResolvedDomain:
    """A company's website, and how sure we are that it is actually theirs."""

    domain: str
    configured: bool  # True from config; False means guessed and only name-checked


def page_mentions_company(html_text: str, company: str) -> bool:
    """
    True if the page looks like it belongs to this company.

    Guarding against parked domains and squatters: `<slug>.com` resolving with
    a 200 proves nothing, but a page that never names the company is not its
    site, and scraping addresses off it would produce contacts for the wrong
    organisation entirely.
    """
    slug = company_slug(company)
    return bool(slug) and slug in re.sub(r"[^a-z0-9]+", "", html_text.lower())


# ---------- fetching ----------

class PageFetcher:
    """
    Fetches public pages, honouring robots.txt.

    robots.txt is checked because this agent reads company sites unattended and
    at some volume. An unreachable robots.txt is treated as permissive, which
    is the convention; a fetch failure is never fatal - one unreachable site
    should not end a discovery run.
    """

    def __init__(self, session: requests.Session | None = None, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self._robots: dict[str, RobotFileParser | None] = {}

    def _rules_for(self, url: str) -> RobotFileParser | None:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            parser = RobotFileParser()
            parser.set_url(urljoin(origin, "/robots.txt"))
            try:
                parser.read()
            except Exception as exc:  # network, TLS, malformed file - all non-fatal
                logger.debug("robots.txt unreadable for %s (%s); proceeding", origin, exc)
                parser = None
            self._robots[origin] = parser
        return self._robots[origin]

    def allowed(self, url: str) -> bool:
        if not self.settings.recruiter.respect_robots_txt:
            return True
        rules = self._rules_for(url)
        return True if rules is None else rules.can_fetch(USER_AGENT, url)

    def get(self, url: str, timeout: int = REQUEST_TIMEOUT_SECONDS) -> str | None:
        """Return page HTML, or None if disallowed, unreachable, or not HTML."""
        if not self.allowed(url):
            logger.info("robots.txt disallows %s - skipping", url)
            return None
        try:
            response = self.session.get(url, timeout=timeout)
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.debug("fetch failed for %s (%s)", url, exc)
            return None
        if "html" not in response.headers.get("Content-Type", "text/html").lower():
            return None
        return response.text


def resolve_domain(company: str, fetcher: PageFetcher, settings: Settings) -> ResolvedDomain | None:
    """
    First candidate domain that both responds and looks like this company's site.

    A configured domain is accepted on reachability alone - it was named
    explicitly, so a homepage that happens not to spell out the company name
    (or renders its name in an image) should not disqualify it.

    Probes use a short timeout because this runs once per company: a homepage
    that needs more than a few seconds to answer is not worth the full request
    budget when there are other candidates to try.
    """
    configured = settings.recruiter.company_domains.get(company.strip().lower(), "").lower()

    for domain in domain_candidates(company, settings):
        url = f"https://{domain}/"

        # Being told no by the company's own domain is an answer about the
        # company, not about one hostname. Probing .io/.ai/.in next would be
        # shopping for an unguarded door, so a disallowed *configured* domain
        # ends the search. A disallowed guess only rules out that guess - it
        # may well be a squatter's site rather than theirs.
        if not fetcher.allowed(url):
            if domain == configured:
                logger.info("%s: %s disallows automated fetching - not probing further",
                            company, domain)
                return None
            continue

        html_text = fetcher.get(url, timeout=DOMAIN_PROBE_TIMEOUT_SECONDS)
        if html_text is None:
            continue
        if domain == configured:
            logger.info("%s: resolved domain %s (configured)", company, domain)
            return ResolvedDomain(domain, configured=True)
        if page_mentions_company(html_text, company):
            logger.info("%s: guessed domain %s (unconfirmed - names the company, "
                        "but was not configured)", company, domain)
            return ResolvedDomain(domain, configured=False)
        logger.debug("%s: %s responded but never names the company", company, domain)

    logger.info("%s: no domain resolved", company)
    return None


# ---------- the three sources ----------

def contacts_from_job_descriptions(company: str, rows) -> list[Contact]:
    """Addresses the company wrote into its own postings."""
    contacts: list[Contact] = []
    for row in rows:
        for email in extract_emails(row["description"] or ""):
            contacts.append(
                Contact(
                    company=company,
                    email=email,
                    source="job_description",
                    source_url=row["url"] or "",
                    job_id=row["id"],
                    confidence=score_contact(email, "job_description"),
                )
            )
    return contacts


def contacts_from_company_site(
    company: str, resolved: ResolvedDomain, fetcher: PageFetcher, settings: Settings
) -> list[Contact]:
    """
    Addresses published on the company's own careers/contact pages.

    Everything scraped from a merely guessed domain is discounted: the site
    names the company, which is decent evidence but not proof it belongs to
    them, and mail sent to a lookalike domain reaches strangers.
    """
    contacts: list[Contact] = []
    pages_fetched = 0
    penalty = 0.0 if resolved.configured else UNCONFIRMED_DOMAIN_PENALTY

    for path in settings.recruiter.careers_paths:
        if pages_fetched >= settings.recruiter.max_pages_per_company:
            break
        url = urljoin(f"https://{resolved.domain}", path)
        html_text = fetcher.get(url)
        if html_text is None:
            continue
        pages_fetched += 1

        names = extract_named_contacts(html_text)
        for email in extract_emails(html_text, include_personal_from_body=False):
            contacts.append(
                Contact(
                    company=company,
                    email=email,
                    source="company_site",
                    source_url=url,
                    name=names.get(email, ""),
                    confidence=round(max(0.0, score_contact(email, "company_site") - penalty), 3),
                )
            )

    logger.info("%s: %d page(s) read, %d address(es) published", company, pages_fetched, len(contacts))
    return contacts


def pattern_contacts(company: str, domain: str, settings: Settings) -> list[Contact]:
    """
    Generic role aliases at a *confirmed* domain - a fallback, never a first choice.

    Restricted to org mailboxes from config. No personal address is ever
    constructed here; see the module docstring. Callers must pass a configured
    domain: an invented mailbox at a guessed domain is a guess squared, and
    the address it produces most likely belongs to someone else entirely.
    """
    return [
        Contact(
            company=company,
            email=f"{alias}@{domain}",
            source="pattern",
            confidence=score_contact(f"{alias}@{domain}", "pattern"),
        )
        for alias in settings.recruiter.generic_aliases
    ]


# ---------- storage ----------

def jobs_for_company(company: str, job_id: int | None = None) -> list:
    """Stored postings to mine for addresses: one job, or all of the company's."""
    init_db()
    with get_connection() as conn:
        if job_id is not None:
            rows = conn.execute(
                "SELECT id, url, description, company FROM jobs WHERE id = ?", (job_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, url, description, company FROM jobs WHERE LOWER(company) = ?",
                (company.strip().lower(),),
            ).fetchall()
    return list(rows)


def store(contacts: list[Contact]) -> int:
    """
    Persist contacts, upgrading a previously-stored guess when a real address turns up.

    Re-running discovery after a company adds a careers page should replace the
    old `pattern` row's confidence, not be ignored as a duplicate - hence the
    upsert rather than INSERT OR IGNORE.
    """
    init_db()
    written = 0
    with get_connection() as conn:
        for contact in contacts:
            cursor = conn.execute(
                """
                INSERT INTO contacts (
                    company, name, title, email, channel, source, source_url,
                    confidence, verified, job_id, discovered_at
                ) VALUES (?, ?, ?, ?, 'email', ?, ?, ?, ?, ?, ?)
                ON CONFLICT (company, email) DO UPDATE SET
                    name        = COALESCE(NULLIF(excluded.name, ''), contacts.name),
                    source      = excluded.source,
                    source_url  = excluded.source_url,
                    confidence  = excluded.confidence,
                    verified    = excluded.verified,
                    job_id      = COALESCE(excluded.job_id, contacts.job_id)
                WHERE excluded.confidence > contacts.confidence
                """,
                (
                    contact.company, contact.name or None, contact.title or None,
                    contact.email, contact.source, contact.source_url,
                    contact.confidence, int(contact.verified), contact.job_id,
                    contact.discovered_at,
                ),
            )
            written += cursor.rowcount
    return written


def load_contacts(company: str) -> list[Contact]:
    """Previously discovered contacts for a company, best first."""
    init_db()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT company, email, source, source_url, name, title, confidence,
                   job_id, channel, profile_url, discovered_at
            FROM contacts WHERE LOWER(company) = ? ORDER BY confidence DESC
            """,
            (company.strip().lower(),),
        ).fetchall()
    return [row_to_contact(row) for row in rows]


def row_to_contact(row) -> Contact:
    """Build a Contact from a `contacts` row. Shared with the outreach agent."""
    return Contact(
        company=row["company"], email=row["email"] or "", source=row["source"],
        source_url=row["source_url"] or "", name=row["name"] or "",
        title=row["title"] or "", confidence=row["confidence"],
        job_id=row["job_id"], channel=row["channel"],
        profile_url=row["profile_url"] or "", discovered_at=row["discovered_at"],
    )


# ---------- orchestration ----------

def discover(
    company: str,
    job_id: int | None = None,
    settings: Settings | None = None,
    fetcher: PageFetcher | None = None,
    persist: bool = True,
) -> list[Contact]:
    """
    Find hiring contacts for one company: postings -> company site -> fallback aliases.

    Guessed aliases are added only when nothing published was found, so a
    company that lists careers@ never also gets four speculative addresses
    competing with it in the outreach queue.
    """
    settings = settings or get_settings()
    fetcher = fetcher or PageFetcher(settings=settings)

    found = contacts_from_job_descriptions(company, jobs_for_company(company, job_id))

    resolved = resolve_domain(company, fetcher, settings)
    if resolved:
        found.extend(contacts_from_company_site(company, resolved, fetcher, settings))

    published = rank(found)
    if not published and resolved and resolved.configured:
        logger.info("%s: nothing published, falling back to generic aliases", company)
        published = rank(pattern_contacts(company, resolved.domain, settings))
    elif not published and resolved:
        logger.info(
            "%s: nothing published, and %s is only a guessed domain - no aliases invented for it",
            company, resolved.domain,
        )

    if persist and published:
        written = store(published)
        logger.info("%s: %d contact(s) found, %d new or improved", company, len(published), written)
    elif not published:
        logger.warning("%s: no contacts found", company)

    return published


def company_for_job(job_id: int) -> str:
    """Company name attached to a stored job."""
    init_db()
    with get_connection() as conn:
        row = conn.execute("SELECT company FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise SystemExit(f"No job with id {job_id}")
    return row["company"]


def companies_with_jobs(limit: int | None = None) -> list[str]:
    """Every company that has a discovered posting, most relevant first."""
    init_db()
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT company, MAX(relevance_score) AS best
            FROM jobs GROUP BY LOWER(company) ORDER BY best DESC
            """
        ).fetchall()
    companies = [row["company"] for row in rows]
    return companies[:limit] if limit else companies


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Find publicly published hiring contacts for a company.",
        epilog=(
            "Only addresses a company has published are used - in its postings or "
            "on its own site. Personal address patterns are never guessed."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--company", type=str, help="Company name to look up.")
    group.add_argument("--job-id", type=int, help="Look up the company behind a stored job.")
    group.add_argument(
        "--all", action="store_true", help="Every company with a discovered posting."
    )
    parser.add_argument("--limit", type=int, default=20, help="With --all, how many companies.")
    parser.add_argument("--no-store", action="store_true", help="Print results without saving.")
    args = parser.parse_args()

    if args.all:
        companies = companies_with_jobs(args.limit)
    elif args.job_id:
        companies = [company_for_job(args.job_id)]
    else:
        companies = [args.company]

    fetcher = PageFetcher()
    total = 0
    for company in companies:
        contacts = discover(
            company,
            job_id=args.job_id,
            fetcher=fetcher,
            persist=not args.no_store,
        )
        total += len(contacts)

        print(f"\n{company}")
        if not contacts:
            print("  no published contact found")
            continue
        for contact in contacts:
            mark = " " if contact.verified else "?"
            who = f" ({contact.name})" if contact.name else ""
            print(f" {mark}[{contact.confidence:.2f}] {contact.email}{who}  <- {contact.source}")

    print(f"\n{total} contact(s) across {len(companies)} company(ies). '?' = unverified guess.")
    if not args.no_store:
        print("Saved to the contacts table; outreach drafting reads from there.")


if __name__ == "__main__":
    main()
