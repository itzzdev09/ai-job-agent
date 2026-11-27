"""
Cold outreach: draft, review, then send.

This is the primary channel in this project's strategy - a mail to a hiring
inbox skips the resume screen that filters most fresher applications out - so
the failure modes worth engineering against are the ones that burn the channel
itself.

Three of them, and what handles each
------------------------------------
1. **Sending something wrong.** A draft with an unfilled `[Company]`
   placeholder, or a claim the resume doesn't support, costs the relationship
   permanently. Drafts are validated mechanically and stored before anything is
   sent, and sending is a separate command with a per-message confirmation.
2. **Burning the sending address.** Volume and spacing are enforced from
   `sent_at` in the database rather than from a counter in memory, so a crash,
   a retry, or a second terminal cannot reset the day's tally. The hard ceiling
   is a hard ceiling.
3. **Mailing the same person twice.** A contact who has already received a
   message for a company is skipped unless explicitly re-drafted.

The LLM writes the words. Everything about who gets contacted, how often, and
whether a message is fit to send is decided by code that can be tested.
"""

from __future__ import annotations

import argparse
import re
import smtplib
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from pydantic import BaseModel, Field

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

from .llm import LLMUnavailable, build_prompt, complete, describe_backend, parse_into
from .recruiter_agent import Contact, row_to_contact

logger = get_logger(__name__)

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "outreach_email.md"

# LinkedIn connection notes cap at 300 characters; staying under 280 means a
# draft is usable as either a note or a DM without being re-cut.
LINKEDIN_MAX_CHARS = 280
EMAIL_MAX_WORDS = 220
EMAIL_MIN_WORDS = 40

# Template slots that survived into the output. Any of these means the model
# left a hole rather than filling it, and the message must not be sent.
PLACEHOLDER_PATTERN = re.compile(
    r"(\[[A-Za-z][^\]]{0,40}\]|\{\{?[a-z_]+\}?\}|"
    r"\b(your name|company name|insert|tbd|xxx+|lorem ipsum)\b)",
    re.IGNORECASE,
)

# Openings that mark a message as a mass-mailed template.
FILLER_PHRASES = (
    "i hope this email finds you well",
    "i hope this message finds you well",
    "to whom it may concern",
    "dear sir/madam",
    "dear sir or madam",
    # "I am writing to express interest in..." is the single most recognisable
    # AI-written cold-email opener. The whole advantage of this channel is not
    # reading like a bot, so the openers are checked, not just requested.
    "writing to express interest",
    "writing to express my interest",
    "writing to express my keen interest",
    "i am writing to apply",
    "i am reaching out to",
    "i wanted to reach out",
)


class OutreachDraft(BaseModel):
    """The model's output for one message."""

    subject: str = Field(default="", description="Email subject line. Empty for LinkedIn.")
    body: str = Field(description="Plain-text message body, no markdown.")
    rationale: str = Field(description="One sentence on the angle taken.")


@dataclass
class Message:
    """A drafted message, before or after sending."""

    contact_id: int
    company: str
    channel: str
    body: str
    subject: str = ""
    job_id: int | None = None
    resume_pdf: str = ""
    status: str = "drafted"
    # Which account sends this. Real outreach (kind='outreach') always goes
    # through 'primary' - see EmailSettings.account_for. 'secondary' only ever
    # appears on kind='verification' rows, which carry the fixed
    # deliverability ping, never the tailored pitch.
    sender: str = "primary"
    drafted_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )


# ---------- validation ----------

@dataclass
class DraftReport:
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors


# Nouns that make "your ..." a statement about the business, as opposed to the
# ordinary courtesies of a cold email ("your review", "your time").
_BUSINESS_NOUNS = (
    "platform", "product", "products", "service", "services", "software",
    "technology", "clients", "customers", "users", "growth", "expansion",
    "funding", "round", "revenue", "mission", "market", "portfolio",
    "operations", "engineering", "practice", "offering",
)

# Verbs that turn a mention into a factual assertion about what a company does.
_FACT_VERBS = (
    "build", "builds", "building", "provide", "provides", "serve", "serves",
    "offer", "offers", "deliver", "delivers", "operate", "operates",
    "specialis", "specializ", "focus", "focuses", "launched", "raised",
    "expanded", "acquired", "grew", "founded", "works with", "working with",
    "helps", "help ", "power", "powers",
)


# Suffixes and location words carried along by a scanned company name, which
# no one writes into a sentence: "NORTHWIND FINANCIAL Gurgaon".
_COMPANY_NOISE = re.compile(
    r"\b(pvt|private|ltd|limited|inc|llp|llc|plc|corp|corporation|"
    r"delhi|new delhi|mumbai|bangalore|bengaluru|hyderabad|chennai|pune|"
    r"gurgaon|gurugram|noida|kolkata|ahmedabad|india)\b",
    re.IGNORECASE,
)


def names_the_company(body: str, company: str) -> bool:
    """
    True if the message actually addresses this employer by name.

    Not an exact substring test. The stored company is often derived from a
    domain ("Northwindgroup") or scanned with a city attached ("NORTHWIND
    FINANCIAL Gurgaon"), while a person writes "Northwind Group" and
    "Northwind". Comparing raw strings rejected a run of perfectly good
    drafts, so the comparison ignores spacing, case and that noise.
    """
    if not company:
        return True

    flat_body = re.sub(r"[^a-z0-9]", "", body.lower())
    cleaned = _COMPANY_NOISE.sub(" ", company)
    flat_company = re.sub(r"[^a-z0-9]", "", cleaned.lower())

    if len(flat_company) >= 4 and flat_company in flat_body:
        return True

    # Failing that, the distinctive first word is enough - "Northwind".
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", cleaned) if len(t) > 3]
    return bool(tokens) and tokens[0].lower() in body.lower()


def _claims_about_company(sentence: str, company: str) -> bool:
    """
    True if a sentence asserts a *fact about the employer's business*.

    Deliberately narrow. An earlier version triggered on the word "your",
    which flagged "My resume is attached for your review" as a claim about the
    company and rejected every draft. A cold email is full of "your"; what
    needs grounding is only the part that tells the employer something about
    themselves.
    """
    lowered = sentence.lower().strip()
    if len(lowered) < 30:
        return False

    # "your recent funding round" - adjectives sit between the possessive and
    # the noun, so an exact "your funding" match misses the common phrasing.
    nouns = "|".join(_BUSINESS_NOUNS)
    about_them = (
        company.lower() in lowered
        or re.search(rf"\byour\s+(?:\w+\s+){{0,2}}({nouns})\b", lowered) is not None
        or re.search(r"\byou\s+(build|serve|provide|offer|deliver)", lowered) is not None
    )
    if not about_them:
        return False

    # A factual assertion carries a verb, a business noun, or a figure. Nouns
    # count on their own because the claims that matter most are noun-shaped:
    # "your Series C funding", "your expansion into Europe".
    return (
        any(verb in lowered for verb in _FACT_VERBS)
        or any(re.search(rf"\b{noun}\b", lowered) for noun in _BUSINESS_NOUNS)
        or bool(re.search(r"\b\d{2,}\b|\b(million|billion|crore|lakh|series [a-e])\b", lowered))
    )


def validate_draft(
    draft: OutreachDraft,
    channel: str,
    contact: Contact,
    finding=None,
) -> DraftReport:
    """
    Mechanical checks a message must pass before it is allowed near a send.

    The prompt asks for all of this; a prompt is a request, not a guarantee.

    `finding` is what the company's own site actually says. When one was
    fetched, any sentence in which the message tells the employer something
    about themselves must be grounded in it - a model asked to be
    knowledgeable about a company will happily invent a funding round, and
    that lands in the inbox of someone who knows it did not happen.
    """
    errors: list[str] = []
    body = draft.body.strip()

    if not body:
        return DraftReport(["body is empty"])

    found = PLACEHOLDER_PATTERN.search(body) or PLACEHOLDER_PATTERN.search(draft.subject)
    if found:
        errors.append(
            f"unfilled placeholder {found.group(0)!r} - the message would go out with a "
            "template slot in it"
        )

    # The Claude CLI has been observed (26 Aug 2026) to silently mangle a
    # single punctuation character - an em dash - into U+FFFD somewhere in its
    # own JSON output, on roughly a third of real calls, for reasons that
    # don't reproduce in isolation and survive python-side UTF-8 repair (see
    # agents.llm._decode_cli_bytes). Whatever the cause, a "�" in a sent
    # email is a visibly broken character in front of a real recruiter, so a
    # draft carrying one is treated exactly like an unfilled placeholder:
    # rejected, not sent.
    if "�" in body or "�" in draft.subject:
        errors.append(
            "contains a corrupted character (U+FFFD) - a CLI encoding glitch, not sendable"
        )

    lowered = body.lower()
    for phrase in FILLER_PHRASES:
        if phrase in lowered:
            errors.append(f"opens with mass-mail filler: {phrase!r}")

    if not names_the_company(body, contact.company):
        errors.append(
            f"never names the company ({contact.company}) - reads as a template blast"
        )

    # Any claim made *about the employer* has to come from the employer's site.
    if finding is not None and finding.usable:
        for sentence in re.split(r"(?<=[.!?])\s+", body):
            if not _claims_about_company(sentence, contact.company):
                continue
            if not finding.supports(sentence):
                errors.append(
                    "makes an unsupported claim about the company: "
                    f"{sentence.strip()[:90]!r} - nothing on their site backs this"
                )
                break

    if channel == "linkedin":
        if len(body) > LINKEDIN_MAX_CHARS:
            errors.append(
                f"{len(body)} chars, over the {LINKEDIN_MAX_CHARS} limit for a LinkedIn note"
            )
        if draft.subject:
            errors.append("LinkedIn messages have no subject line")
    else:
        words = len(body.split())
        if words > EMAIL_MAX_WORDS:
            errors.append(f"{words} words - too long for a cold email (max {EMAIL_MAX_WORDS})")
        if words < EMAIL_MIN_WORDS:
            errors.append(f"only {words} words - too thin to be worth sending")
        if not draft.subject.strip():
            errors.append("email has no subject line")

    return DraftReport(errors)


# ---------- rate limiting, read from the database ----------

def sent_today(now: datetime | None = None, account: str = "primary") -> int:
    """How many messages this account has actually sent today, per the audit trail."""
    now = now or datetime.now(timezone.utc)
    today = now.date().isoformat()
    init_db()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM outreach WHERE status = 'sent' AND sender = ? "
            "AND sent_at LIKE ?",
            (account, f"{today}%"),
        ).fetchone()
    return row["n"]


def seconds_since_last_send(now: datetime | None = None, account: str = "primary") -> float | None:
    """Seconds since this account's last send, or None if it has never sent."""
    now = now or datetime.now(timezone.utc)
    init_db()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT MAX(sent_at) AS last FROM outreach WHERE status = 'sent' AND sender = ?",
            (account,),
        ).fetchone()
    if row is None or not row["last"]:
        return None
    last = datetime.fromisoformat(row["last"])
    return (now - last).total_seconds()


def remaining_quota(settings: Settings, account: str = "primary") -> int:
    """
    How many more messages this account may send today.

    Three limits, and the tightest wins:

    * the daily goal, which is a target to aim at;
    * the hard ceiling, which protects the sending address and cannot be
      spent past by a run that drafted more than expected;
    * that account's own campaign ramp and bounce circuit breaker.

    The ramp was previously computed but never consulted here, which made it
    decorative - a send would happily run to the ceiling while the schedule
    said otherwise, and the breaker could not stop anything.

    Computed per account, on purpose: the daily goal and ceiling in
    `daily_goals` are shared config, but each account's *actual* quota depends
    on its own send history, so a secondary account absorbing the risky tier
    ramps and can be halted independently of the primary one.
    """
    already = sent_today(account=account)
    ceiling = min(settings.daily_goals.outreach, settings.daily_goals.outreach_hard_ceiling)
    quota = max(0, ceiling - already)

    try:
        from agents.campaign import allowance

        today = allowance(settings, account=account)
        if today.halted:
            logger.error("Campaign halted for %s: %s", account, today.reason)
            return 0
        return min(quota, today.remaining)
    except Exception as exc:
        # A pacing failure must not silently lift the limit.
        logger.warning("Could not read the campaign allowance (%s) - using the ceiling", exc)
        return quota


def auto_send_eligible(draft: dict, settings: Settings) -> tuple[bool, str]:
    """
    Whether one draft may go out without a human confirming it.

    Every condition here is about the recipient being real and the message
    being sound - the two ways an unattended send does damage that a review
    would have caught. Returns the reason as well as the verdict so a held
    message can explain itself instead of just not appearing.
    """
    rules = settings.auto_send
    if not rules.enabled:
        return False, "auto-send is off"
    if draft["channel"] != "email":
        return False, "not an email channel"
    if draft.get("kind") == "follow_up":
        return False, "follow-ups are confirmed by hand"
    if not draft.get("email"):
        return False, "no address"
    if draft.get("source") not in rules.allowed_sources:
        return False, f"source {draft.get('source')!r} is not auto-sendable"
    if (draft.get("confidence") or 0) < rules.min_confidence:
        return False, f"confidence {draft.get('confidence')} below {rules.min_confidence}"
    if not draft.get("verified"):
        return False, "contact is an unverified guess"
    if draft.get("retired_reason"):
        return False, f"address was retired: {draft['retired_reason']}"
    # A draft can outlive the judgement that let it be written: a bounce
    # arriving between drafting and sending flags every sibling at that domain,
    # and this is the last point where that news can still stop the send.
    from agents.list_hygiene import HOLD_THRESHOLD

    if (draft.get("risk_score") or 0) >= HOLD_THRESHOLD:
        return False, f"risk score {draft['risk_score']:.2f} - needs a human to look"
    if not draft.get("subject"):
        return False, "no subject line"
    return True, "meets every auto-send condition"


def wait_for_spacing(settings: Settings, sleeper=time.sleep, account: str = "primary") -> None:
    """Pause until enough time has passed since this account's last send."""
    elapsed = seconds_since_last_send(account=account)
    minimum = settings.daily_goals.min_seconds_between_emails
    if elapsed is not None and elapsed < minimum:
        delay = minimum - elapsed
        logger.info("Spacing sends on %s: waiting %.0fs", account, delay)
        sleeper(delay)


# ---------- selecting who to write to ----------

# Local parts that mean "this mailbox is for hiring". A role alias is a better
# recipient than a named individual scraped off a company's site, whatever the
# confidence score says: the alias is read by someone whose job is recruiting,
# while the named person is usually press, sales or investor relations and
# never asked to receive a resume.
HIRING_ALIASES = ("careers", "career", "hr", "jobs", "job", "recruiting",
                  "recruitment", "talent", "hiring", "askhr")

# Consumer mail providers. An address here is someone's personal account,
# not their employer's - reachable, but a colder and more filtered channel.
FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com",
    "rediffmail.com", "live.com", "ymail.com", "aol.com", "icloud.com",
})

# Mailboxes that exist for something else entirely. Job outreach to these is
# low-value at best and reads as spam at worst.
WRONG_MAILBOXES = ("support", "info", "inquiry", "enquiry", "sales", "billing",
                   "press", "media", "investor", "legal", "privacy", "abuse",
                   # Shared operational mailboxes: "pune_ops@" is a depot
                   # rota, not a person who reads job applications.
                   "_ops", "ops@", "accounts", "finance", "admin@", "helpdesk")


def is_role_alias(local: str) -> bool:
    """True if a mailbox name denotes a function rather than a person."""
    return any(
        local == alias or local.startswith(f"{alias}-") or local.startswith(f"{alias}.")
        or local.startswith(f"{alias}_")
        for alias in HIRING_ALIASES
    )


def looks_like_a_person(local: str) -> bool:
    """
    True if a mailbox name reads as an individual's rather than a function's.

    Deliberately crude - "firstname.lastname", "f.lastname", "firstname123" -
    because the cost of being wrong is only ordering, and the alternative is a
    name database that would be wrong in different ways.
    """
    if is_role_alias(local) or any(word in local for word in WRONG_MAILBOXES):
        return False
    stripped = re.sub(r"[._-]", "", local)
    return len(stripped) >= 4 and any(sep in local for sep in "._-") or len(stripped) >= 6


def mailbox_rank(email: str, source: str) -> int:
    """
    Ordering preference for a recipient. Higher is better.

    Two things drive this, both learned the hard way:

    Confidence measures whether an address *exists*, not whether its owner
    should receive a resume - it once put `claire.dubois@chemco-demo.com`, a name
    lifted off a corporate page, ahead of Chemco's actual HR alias.

    And role aliases are worse targets than they look. `careers@stripe.com`
    bounced outright with "address not found", and `hr@gadgetco-demo.com` failed the
    same way earlier: big employers route hiring through an ATS and never
    create the mailbox people assume exists. A named human who published their
    address in a hiring post is reading that inbox; `careers@` frequently is
    not a mailbox at all.
    """
    if not email or "@" not in email:
        return -1
    local = email.split("@", 1)[0].lower()

    if any(word in local for word in WRONG_MAILBOXES):
        return 0

    person = looks_like_a_person(local)
    published_for_hiring = source in ("social_post", "job_description")
    domain = email.split("@", 1)[1]
    personal = domain in FREE_MAIL_DOMAINS

    if person and published_for_hiring:
        return 4   # they put this address in the post to receive applications
    if person and not personal:
        return 3   # a real human at their employer's own domain
    if published_for_hiring:
        return 2   # an alias, but one the employer published for this role
    if person and personal:
        # A personal gmail/hotmail scraped into a directory. Reachable, but a
        # personal inbox filters unsolicited mail hardest, the address is the
        # likeliest in the list to be stale, and writing to someone's private
        # account about a job is a colder approach than their work address.
        return 2
    if is_role_alias(local):
        return 1   # careers@/hr@ - often does not exist at all
    return 1


def pending_contacts(
    company: str | None = None, limit: int = 25, include_risky: bool = False
) -> list[tuple[int, Contact]]:
    """
    Contacts with no message yet, best first.

    An unverified guess is never drafted to: those exist to be checked by a
    human, and mailing one is how a resume ends up at a stranger's address.

    Four filters, applied in order of how certain each one is:

    * **Retired addresses never appear.** `retired_reason` is set by a bounce
      or by a dead domain - evidence, not inference - and is permanent.
    * **A source that needs a ping waits for one.** `email.source_routing`
      marks the riskiest sources (a compiled directory of unknown age) as
      needing a `secondary`-account deliverability check before `primary` is
      allowed to draft them real outreach - see
      `agents.outreach_agent.send_verification_pings`. A contact that has
      never been pinged, or whose ping is still in flight, is not eligible
      yet; one that failed is already excluded by `retired_reason`.
    * **Risky addresses wait.** `list_hygiene` scores what it cannot prove, and
      anything at or above the hold threshold stays out unless asked for
      explicitly. This is the layer that keeps `careers@`-style aliases and
      deactivated intern accounts from being drafted to before a human has
      looked.
    * **One address per unproven domain.** The canary gate. Four contacts at
      one employer under a guessed pattern is four bounces from one mistake, so
      the first one settles the question for the rest.
    * **A contact whose draft already failed validation waits too.**
      `draft_failed_at` is set by `draft_all` when the LLM's attempt got
      rejected (usually thin company-site content that can't support a
      specific-sounding email) - without this a failed contact looks
      identical to a never-attempted one, and every fresh run re-selects and
      re-pays for the same failures at the top of the ranking before reaching
      anything new. This is a skip, not a retirement: nothing about the
      contact is wrong, only what could be written about it so far.

    Ordering is by *suitability* first, then risk, then confidence - see
    mailbox_rank. Mailboxes that exist for support or press are dropped
    entirely rather than merely deprioritised.
    """
    from agents.list_hygiene import HOLD_THRESHOLD, canary_filter

    settings = get_settings()
    init_db()
    query = """
        SELECT c.id AS contact_id, c.*
        FROM contacts c
        WHERE c.verified = 1
          AND c.retired_reason IS NULL
          AND c.draft_failed_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM outreach o
              WHERE o.contact_id = c.id AND o.status IN ('drafted', 'sent')
                AND o.kind = 'outreach'
          )
    """
    params: list = []
    if not include_risky:
        # NULL means never scored, which is not evidence of risk - a contact
        # discovered since the last sweep must not be silently unreachable.
        query += " AND COALESCE(c.risk_score, 0) < ?"
        params.append(HOLD_THRESHOLD)
    if company:
        query += " AND LOWER(c.company) = ?"
        params.append(company.strip().lower())
    # Ordering happens in Python: the ranking is a judgement about who should
    # receive a resume, which does not belong in SQL.
    query += " ORDER BY c.confidence DESC LIMIT ?"
    params.append(limit * 6)

    with get_connection() as conn:
        rows = conn.execute(query, params).fetchall()
        verified_contact_ids = {
            r["contact_id"] for r in conn.execute(
                "SELECT contact_id FROM outreach WHERE kind = 'verification' AND status = 'sent'"
            )
        }

    ranked = []
    for row in rows:
        rank = mailbox_rank(row["email"] or "", row["source"] or "")
        if rank == 0:
            logger.info(
                "Skipping %s - a %s mailbox is not where a resume belongs",
                row["email"], (row["email"] or "@").split("@")[0],
            )
            continue
        if (
            settings.email.needs_verification(row["source"] or "")
            and row["contact_id"] not in verified_contact_ids
        ):
            logger.info(
                "Skipping %s - not yet checked via the secondary account",
                row["email"],
            )
            continue
        ranked.append((rank, -(row["risk_score"] or 0.0), row["confidence"] or 0.0, row))

    ranked.sort(key=lambda item: (-item[0], -item[1], -item[2]))

    released, held = canary_filter([row for *_, row in ranked])
    for row in held:
        logger.info(
            "Holding %s - another address at %s goes first, so one bad pattern "
            "costs one bounce instead of several",
            row["email"], (row["email"] or "@").split("@")[-1],
        )

    return [(row["contact_id"], row_to_contact(row)) for row in released[:limit]]


def best_job_for(company: str) -> dict | None:
    """The strongest discovered posting at a company, to anchor the message."""
    init_db()
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT id, title, description, url FROM jobs
            WHERE LOWER(company) = ? ORDER BY relevance_score DESC LIMIT 1
            """,
            (company.strip().lower(),),
        ).fetchone()
    return dict(row) if row else None


# ---------- drafting ----------

def candidate_summary(settings: Settings) -> str:
    """
    The factual base the message may draw on: the master resume, as text.

    Passing the real resume rather than a hand-written blurb is what keeps the
    no-invention rule enforceable - anything the model claims has to be
    traceable to something in here.
    """
    source = settings.paths.resume_source
    if not source.exists():
        raise FileNotFoundError(f"Master resume not found at {source}")

    latex = source.read_text(encoding="utf-8")
    # Strip LaTeX commands to plain text; the model needs the facts, not the markup.
    text = re.sub(r"\\[a-zA-Z]+\*?(\[[^\]]*\])?", " ", latex)
    text = re.sub(r"[{}$&%~^\\]", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def name_matches_email(name: str, email: str) -> bool:
    """
    True if a contact's name plausibly belongs to the address we would send to.

    A hiring post is often *reposted* by an aggregator account, so the post's
    author and the address published inside it are frequently different people:
    a post by "SkillUp Training" carrying "rohan.mehta2@bigco-demo.com" would otherwise
    open "Hi SkillUp," to a man called Rohan. Greeting a recruiter by a stranger's
    name is worse than not greeting them by name at all, so the name is used
    only when the address corroborates it.
    """
    if not name or not email or "@" not in email:
        return False

    local = email.split("@", 1)[0].lower()
    parts = [part for part in re.split(r"[^a-z]+", name.lower()) if len(part) > 2]
    return any(part in local for part in parts)


def greeting_name(full_name: str, email: str) -> str:
    """
    The name to open the message with.

    Not simply the first token. Indian directories frequently list people
    surname-first and in capitals - "KONDAPALLI MEENA" beside
    supriya.d@... - and greeting someone by their surname reads as a mail
    merge. The address is the tiebreak: whichever part of the name appears in
    it is the part they are called by.
    """
    parts = [p for p in re.split(r"[\s.]+", full_name.strip()) if p]
    if not parts:
        return ""

    local = email.split("@", 1)[0].lower() if "@" in email else ""
    if local:
        for part in parts:
            if len(part) > 2 and part.lower()[:4] in local.replace(".", "").replace("_", ""):
                return part.title()

    return parts[0].title()


def build_user_message(contact: Contact, job: dict | None, settings: Settings,
                       finding=None) -> str:
    """Assemble everything the model needs for one message."""
    lines = [
        f"# Channel\n\n{contact.channel}\n",
        f"# Company\n\n{contact.company}\n",
    ]

    usable_name = contact.name if name_matches_email(contact.name or "", contact.email or "") else ""
    if not usable_name and contact.name and contact.channel == "linkedin":
        # On LinkedIn the name is the addressee by construction - there is no
        # address to corroborate it against.
        usable_name = contact.name

    if usable_name:
        first_name = greeting_name(usable_name, contact.email or "")
        lines.append(f"# Contact\n\n{usable_name} (address them as {first_name})")
        if contact.title:
            lines.append(f"Their role: {contact.title}\n")
    else:
        lines.append("# Contact\n\nName unknown - use a neutral opening, do not guess a name.\n")

    if job:
        description = (job.get("description") or "")[:2500]
        lines.append(f"# The role\n\n{job['title']}\n\n{description}\n")
    else:
        lines.append(
            "# The role\n\nNo specific posting. Ask about openings suited to an "
            "early-career candidate, and do not name a role that was not advertised.\n"
        )

    lines.append(f"# Candidate summary (the ONLY facts you may use)\n\n{candidate_summary(settings)}")
    return "\n".join(lines)


def draft_message(
    contact: Contact, job: dict | None = None, settings: Settings | None = None,
    research_company: bool = True,
) -> OutreachDraft:
    """
    Ask Claude for one message, and reject it if it fails validation.

    The company is researched first so the model has a real source for
    anything it says about the employer, and the draft is then checked against
    that same source. Research failing is not an error - it just means the
    message will be written about the candidate only.
    """
    settings = settings or get_settings()

    finding = None
    if research_company and contact.email and "@" in contact.email:
        try:
            from agents.company_research import research

            finding = research(contact.company, contact.email.split("@", 1)[1])
        except Exception as exc:
            logger.debug("Research failed for %s (%s)", contact.company, exc)

    draft = complete(
        PROMPT_PATH.read_text(encoding="utf-8"),
        build_user_message(contact, job, settings, finding),
        OutreachDraft,
        settings,
    )

    report = validate_draft(draft, contact.channel, contact, finding)
    if not report.ok:
        for error in report.errors:
            logger.error("Draft rejected for %s: %s", contact.handle, error)
        raise ValueError(f"Draft failed validation with {len(report.errors)} error(s)")

    return draft


# ---------- manual mode, batched ----------

class BatchDraft(BaseModel):
    """One message in a batch reply, tied back to its contact by index."""

    index: int = Field(description="The contact number this message is for.")
    subject: str = Field(default="", description="Email subject. Empty for LinkedIn.")
    body: str = Field(description="Plain-text message body.")
    rationale: str = Field(default="", description="One sentence on the angle taken.")


class BatchResult(BaseModel):
    """The whole batch: one message per contact given."""

    messages: list[BatchDraft]


def build_batch_message(
    pending: list[tuple[int, Contact]], settings: Settings
) -> str:
    """
    Assemble one prompt covering every pending contact.

    Batching is what makes running on a Claude Pro subscription practical: the
    difference between pasting once a day and pasting thirty times. The
    candidate summary appears once at the top rather than per message, which
    also keeps the prompt far smaller than the sum of individual ones.
    """
    lines = [
        f"# Candidate summary (the ONLY facts any message may use)\n\n"
        f"{candidate_summary(settings)}\n",
        "---\n",
        f"# Write {len(pending)} messages\n",
        "One message per contact below. Return them by index. Apply every rule "
        "above to each one independently - they go to different people and must "
        "not read as the same template.\n",
    ]

    for index, (_contact_id, contact) in enumerate(pending):
        job = best_job_for(contact.company)
        lines.append(f"\n## Contact {index}\n")
        lines.append(f"Channel: {contact.channel}")
        lines.append(f"Company: {contact.company}")
        if contact.name:
            lines.append(f"Name: {contact.name} (address them as {contact.name.split()[0]})")
        else:
            lines.append("Name: unknown - neutral opening, do not guess a name.")
        if contact.title:
            lines.append(f"Their role: {contact.title}")
        if job:
            lines.append(f"Role they're hiring for: {job['title']}")
            description = (job.get("description") or "").strip()
            if description:
                lines.append(f"From the posting: {description[:900]}")
        else:
            lines.append("No specific posting - ask about early-career openings.")

    return "\n".join(lines)


def write_batch_request(
    pending: list[tuple[int, Contact]], path: Path, settings: Settings
) -> Path:
    """Write a paste-into-Claude prompt covering every pending contact."""
    body = "\n".join([
        "# Outreach drafting request",
        "",
        f"Paste everything below into Claude. It will write {len(pending)} messages.",
        "Save the JSON reply to a file, then run:",
        "",
        "  python -m agents.outreach_agent --manual --response <reply.json>",
        "",
        "---",
        "",
        build_prompt(
            PROMPT_PATH.read_text(encoding="utf-8"),
            build_batch_message(pending, settings),
            BatchResult,
        ),
    ])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def ingest_batch(
    raw: str, pending: list[tuple[int, Contact]], settings: Settings | None = None
) -> tuple[list[int], list[str]]:
    """
    Validate and store a batch reply. Returns (stored draft ids, rejections).

    Each message is validated exactly as an API-generated one would be, so a
    hand-run batch cannot slip a message with a placeholder or a missing
    company name into the send queue.
    """
    settings = settings or get_settings()
    result = parse_into(raw, BatchResult)

    stored: list[int] = []
    rejected: list[str] = []

    for message in result.messages:
        if not 0 <= message.index < len(pending):
            rejected.append(f"index {message.index} is not one of the contacts given")
            continue

        contact_id, contact = pending[message.index]
        draft = OutreachDraft(
            subject=message.subject, body=message.body, rationale=message.rationale
        )

        # No finding here: the manual batch path writes every message in one
        # pass with no per-company research, so there is nothing to check a
        # company claim against and the grounding check is skipped.
        report = validate_draft(draft, contact.channel, contact)
        if not report.ok:
            rejected.append(f"{contact.handle}: {report.errors[0]}")
            continue

        job = best_job_for(contact.company)
        stored.append(store_draft(Message(
            contact_id=contact_id,
            company=contact.company,
            channel=contact.channel,
            subject=draft.subject,
            body=draft.body,
            job_id=job["id"] if job else None,
            sender=settings.email.account_for(contact.source),
            # draft_all sets this; without it here, a manual draft that
            # promises an attachment relies entirely on send_drafts' recovery
            # fallback to find one at send time. That fallback exists for
            # when a resume genuinely goes missing between drafting and
            # sending, not to paper over this path skipping the step - so
            # it's set the same way here.
            resume_pdf=str(resume_attachment(settings) or ""),
        )))

    return stored, rejected


def store_draft(message: Message) -> int:
    """Save a draft and return its id."""
    init_db()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO outreach (
                contact_id, job_id, company, channel, subject, body,
                status, resume_pdf, drafted_at, sender
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.contact_id, message.job_id, message.company, message.channel,
                message.subject or None, message.body, message.status,
                message.resume_pdf or None, message.drafted_at, message.sender,
            ),
        )
        return cursor.lastrowid


# ---------- sending ----------

def resume_attachment(settings: Settings) -> Path | None:
    """
    The resume PDF to attach, or None if there isn't one.

    Prefers the freshly compiled copy in downloads/ over the checked-in one,
    since the compiled copy is what `compile_agent` produces from the current
    main.tex.
    """
    if not settings.email.attach_resume:
        return None

    candidates = [
        settings.paths.downloads / "resume_main.pdf",
        *sorted(
            settings.paths.downloads.glob("resume_*.pdf"),
            key=lambda p: p.stat().st_mtime, reverse=True,
        ),
        settings.paths.resume_source.with_suffix(".pdf"),
    ]
    return next((path for path in candidates if path.exists()), None)


def promises_an_attachment(body: str) -> bool:
    """True if the message text tells the reader a resume is attached."""
    lowered = body.lower()
    return any(
        phrase in lowered
        for phrase in (
            "resume is attached", "attached my resume", "attaching my resume",
            "attached is my resume", "resume attached", "please find my resume",
            "attached for your review", "i've attached", "i have attached",
        )
    )


@dataclass(frozen=True)
class _AccountCredentials:
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    from_name: str
    reply_to: str


def account_credentials(settings: Settings, account: str) -> _AccountCredentials:
    """
    The SMTP identity for 'primary' or 'secondary'.

    A single lookup point, so build_email and send_email can never disagree
    about which account a message actually goes through - that disagreement
    is exactly the bug that would let a compiled_list contact's message carry
    a `From:` header from one account but authenticate and send through the
    other.
    """
    if account == "secondary":
        secondary = settings.email.secondary
        return _AccountCredentials(
            secondary.smtp_host, secondary.smtp_port, secondary.smtp_user,
            secondary.smtp_password, secondary.from_name, secondary.reply_to,
        )
    return _AccountCredentials(
        settings.email.smtp_host, settings.email.smtp_port, settings.email_smtp_user,
        settings.email_smtp_password, settings.email.from_name, settings.email.reply_to,
    )


def build_email(
    contact: Contact, subject: str, body: str, settings: Settings,
    attachment: Path | None = None, account: str = "primary",
) -> EmailMessage:
    """Compose the MIME message, attaching the tailored resume when there is one."""
    creds = account_credentials(settings, account)
    message = EmailMessage()
    message["From"] = (
        f"{creds.from_name} <{creds.smtp_user}>" if creds.from_name else creds.smtp_user
    )
    message["To"] = contact.email
    message["Subject"] = subject
    if creds.reply_to:
        message["Reply-To"] = creds.reply_to
    message.set_content(body)

    if attachment and attachment.exists():
        message.add_attachment(
            attachment.read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=attachment.name,
        )

    return message


def send_email(message: EmailMessage, settings: Settings, account: str = "primary") -> None:
    """Deliver one message over SMTP through the given account. Raises on failure."""
    creds = account_credentials(settings, account)
    if not creds.smtp_user or not creds.smtp_password:
        env_suffix = "_SECONDARY" if account == "secondary" else ""
        raise RuntimeError(
            f"EMAIL_SMTP_USER{env_suffix} / EMAIL_SMTP_PASSWORD{env_suffix} are not set "
            "in .env. For Gmail, enable 2FA and create a 16-character App Password - a "
            "normal account password will be rejected."
        )

    with smtplib.SMTP(creds.smtp_host, creds.smtp_port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(creds.smtp_user, creds.smtp_password)
        smtp.send_message(message)


def mark_sent(outreach_id: int, when: datetime | None = None) -> None:
    """
    Record a successful send, and credit the recipient's domain.

    The domain note is what releases the rest of that employer's contacts from
    the canary gate: until one message has gone somewhere without bouncing,
    every other address at the same domain is an untested guess.
    """
    from agents.list_hygiene import record_send

    when = when or datetime.now(timezone.utc)
    with get_connection() as conn:
        conn.execute(
            "UPDATE outreach SET status = 'sent', sent_at = ?, error = NULL WHERE id = ?",
            (when.isoformat(timespec="seconds"), outreach_id),
        )
        row = conn.execute(
            "SELECT c.email FROM outreach o JOIN contacts c ON c.id = o.contact_id "
            "WHERE o.id = ?", (outreach_id,),
        ).fetchone()
        if row and row["email"]:
            record_send(conn, row["email"])


def mark_failed(outreach_id: int, error: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE outreach SET status = 'failed', error = ? WHERE id = ?",
            (error[:500], outreach_id),
        )


def handle_send_failure(email: str, contact_id: int, error: str) -> int | None:
    """
    Fold a send-time SMTP failure into the same evidence `inbox_agent` uses.

    A batch on 11 Aug 2026 hit a 40% synchronous-rejection rate, and every one
    of those messages initially only got `mark_failed` - the outreach row was
    marked failed, but the contact stayed `verified` and eligible to be
    redrafted, and its domain siblings learned nothing. That is a real gap:
    Gmail's relay surfaces a dead-mailbox rejection back synchronously during
    `send_message` for a meaningful share of destinations, so this evidence is
    exactly as good as a bounce `inbox_agent` reads later by IMAP, and was
    being thrown away.

    Returns the number of sibling contacts flagged, or None if the failure
    wasn't classified as permanent (a block, a greylist, a timeout - never a
    reason to retire a contact that might simply need a retry).
    """
    from agents.inbox_agent import is_permanent
    from agents.list_hygiene import record_bounce, retire

    if not is_permanent(error):
        return None

    with get_connection() as conn:
        retire(conn, contact_id, f"hard bounce (send-time): {error[:180]}", "no_mailbox")
        return record_bounce(conn, email, permanent=True)


def load_drafts(company: str | None = None, limit: int = 50) -> list[dict]:
    """
    Unsent outreach and follow-up drafts, oldest first, with their contact
    details. Anyone who has since replied is left out.

    Verification pings are excluded: a verification ping is also a 'drafted' row
    in this table, and without this filter one left unsent between
    draft_verification_batch and send_verification_pings would be picked up
    here too - sent through send_drafts' auto-send / attachment-recovery
    logic, none of which a ping's fixed, resume-less content was written for.
    """
    init_db()
    query = """
        SELECT o.id, o.company, o.channel, o.subject, o.body, o.resume_pdf, o.sender,
               o.kind,
               c.id AS contact_id, c.email, c.name, c.profile_url, c.confidence, c.source,
               c.verified, c.risk_score, c.retired_reason
        FROM outreach o JOIN contacts c ON c.id = o.contact_id
        WHERE o.status = 'drafted' AND o.kind IN ('outreach', 'follow_up')
          AND NOT EXISTS (SELECT 1 FROM outreach r
                           WHERE r.contact_id = o.contact_id AND r.replied_at IS NOT NULL)
    """
    params: list = []
    if company:
        query += " AND LOWER(o.company) = ?"
        params.append(company.strip().lower())
    query += " ORDER BY o.id LIMIT ?"
    params.append(limit)

    with get_connection() as conn:
        return [dict(row) for row in conn.execute(query, params).fetchall()]


# ---------- commands ----------

def draft_all(company: str | None, limit: int, settings: Settings | None = None) -> list[int]:
    """Draft a message for each pending contact. Returns the new draft ids."""
    settings = settings or get_settings()
    drafted: list[int] = []

    for contact_id, contact in pending_contacts(company, limit):
        job = best_job_for(contact.company)
        try:
            draft = draft_message(contact, job, settings)
        except LLMUnavailable:
            # Not a per-contact problem: no backend means no drafting at all,
            # so surface it once instead of logging the same failure per contact.
            raise
        except Exception as exc:
            logger.warning("Could not draft for %s (%s)", contact.handle, exc)
            with get_connection() as conn:
                conn.execute(
                    "UPDATE contacts SET draft_failed_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), contact_id),
                )
            continue

        message = Message(
            contact_id=contact_id,
            company=contact.company,
            channel=contact.channel,
            subject=draft.subject,
            body=draft.body,
            job_id=job["id"] if job else None,
            # Without this the row stores no attachment path, the send finds
            # nothing to attach, and the message goes out saying "my resume is
            # attached" with no resume on it. The body promises it, so the
            # draft has to carry it.
            resume_pdf=str(resume_attachment(settings) or ""),
            sender=settings.email.account_for(contact.source),
        )
        drafted.append(store_draft(message))
        logger.info("Drafted %s message to %s (%s)", contact.channel, contact.handle, draft.rationale)

    return drafted


def send_drafts(
    company: str | None,
    settings: Settings | None = None,
    assume_yes: bool = False,
    sleeper=time.sleep,
) -> int:
    """
    Send approved drafts, respecting each account's daily cap and spacing.

    LinkedIn drafts are never transmitted from here: they are printed for the
    user to paste into LinkedIn themselves. Automating messages into someone's
    LinkedIn inbox is both against LinkedIn's terms and the fastest way to lose
    the account this whole pipeline depends on.

    A draft's `sender` was fixed when it was written (see `Message.sender`),
    so this never re-derives which account a contact should use - it only
    tracks each account's own quota, spacing and auto-send count, and one
    account running out never stops the other. Quota is checked per draft
    rather than by breaking the loop, because drafts for both accounts are
    interleaved in `o.id` order and an exhausted primary account must not
    silently stop secondary drafts further down the list.
    """
    from browser.page_session import confirm

    settings = settings or get_settings()
    accounts = ["primary", "secondary"] if settings.email.secondary.configured else ["primary"]
    quota = {account: remaining_quota(settings, account=account) for account in accounts}
    auto_sent = {account: 0 for account in accounts}
    exhausted_announced: set[str] = set()

    if all(q <= 0 for q in quota.values()):
        summary = ", ".join(f"{a}: {sent_today(account=a)} sent" for a in accounts)
        print(f"\nDaily send limit reached ({summary} today). Nothing sent.")
        return 0

    sent = 0
    for draft in load_drafts(company):
        account = draft["sender"] if draft["sender"] in quota else "primary"

        if quota.get(account, 0) <= 0:
            if account not in exhausted_announced:
                print(f"\n[{account}] daily limit reached - remaining drafts for this "
                      "account will wait for tomorrow.")
                exhausted_announced.add(account)
            continue

        # Drafting and sending are separate steps, sometimes days apart, and a
        # bounce read in between is exactly the news that should stop this. A
        # retired address is not offered for confirmation at all - there is no
        # answer to "send this?" that makes mailing a known-dead mailbox right.
        if draft["retired_reason"]:
            mark_failed(draft["id"], f"contact retired before sending: {draft['retired_reason']}")
            logger.warning(
                "Dropping the draft to %s - %s", draft["email"], draft["retired_reason"]
            )
            print(f"\nDROPPED {draft['email']}: {draft['retired_reason']}")
            continue

        recipient = draft["email"] or draft["profile_url"]
        account_tag = f" via {account}" if len(accounts) > 1 else ""
        print(f"\n--- to {draft['name'] or recipient} at {draft['company']}{account_tag} ---")
        if draft["subject"]:
            print(f"Subject: {draft['subject']}")
        print(draft["body"])
        print("---")

        if draft["channel"] == "linkedin":
            print(f"LinkedIn message - send it yourself at {draft['profile_url']}")
            continue

        # The trust ramp: a draft that clears every auto-send condition goes
        # without asking. Anything else still needs a human, and says why.
        automatic, reason = auto_send_eligible(draft, settings)
        if automatic and auto_sent[account] < settings.auto_send.max_per_run:
            print(f"auto-sending ({reason})")
            auto_sent[account] += 1
        elif not confirm("Send this email?", assume_yes=assume_yes):
            print(f"skipped (held for review: {reason})" if not automatic else "skipped")
            continue

        wait_for_spacing(settings, sleeper=sleeper, account=account)

        contact = Contact(
            company=draft["company"], email=draft["email"], source="stored",
            name=draft["name"] or "", channel=draft["channel"],
        )
        attachment = Path(draft["resume_pdf"]) if draft["resume_pdf"] else None
        if attachment is not None and not attachment.exists():
            attachment = None

        # The body says "my resume is attached". If it isn't, the message makes
        # the sender look careless to every recipient, and there is no way to
        # take it back - so it does not go out at all. This check exists
        # because exactly that happened: six messages promised an attachment
        # and carried none.
        if attachment is None and promises_an_attachment(draft["body"]):
            recovered = resume_attachment(settings)
            if recovered is None:
                mark_failed(draft["id"], "body promises a resume but none could be found")
                logger.error(
                    "Not sending to %s: the message says the resume is attached and "
                    "no resume file exists", draft["email"],
                )
                print("HELD: promises an attachment that does not exist")
                continue
            attachment = recovered
            logger.info("Attached %s - the body promised it", recovered.name)

        try:
            send_email(
                build_email(
                    contact, draft["subject"] or "", draft["body"], settings, attachment,
                    account=account,
                ),
                settings, account=account,
            )
        except Exception as exc:
            mark_failed(draft["id"], str(exc))
            flagged = handle_send_failure(draft["email"], draft["contact_id"], str(exc))
            logger.error("Send failed for %s via %s: %s", draft["email"], account, exc)
            print(f"FAILED: {exc}")
            if flagged is not None:
                print(f"  retired {draft['email']} - {flagged} sibling(s) at its domain flagged")
            continue

        mark_sent(draft["id"])
        quota[account] -= 1
        sent += 1
        print(f"sent via {account} ({sent_today(account=account)} today on this account)")

    return sent


# ---------- verification pings (secondary account, never the pitch) ----------
#
# A ping settles whether an address is alive before the job search is ever
# mentioned to it. It is deliberately generic - no resume, no "MCA candidate",
# no attachment - and lives in `outreach` with kind='verification' rather than
# 'outreach', which is what stops it from counting as "already contacted" and
# blocking the real message that might follow it from `primary`. the user's
# instruction, 11 Aug 2026: the secondary account checks: it does not
# advertise.

VERIFICATION_SUBJECT = "Quick check"


def _ping_body(contact: Contact) -> str:
    name = contact.name if name_matches_email(contact.name or "", contact.email or "") else ""
    first = greeting_name(name, contact.email or "") if name else ""
    greeting = f"Hi {first}," if first else "Hi,"
    sender = get_settings().applicant.full_name.split(" ")[0]
    return (
        f"{greeting}\n\n"
        "Just confirming this address is active and monitored - no need to reply to this.\n\n"
        f"Thanks,\n{sender}"
    )


def pending_verification_targets(limit: int = 25) -> list[tuple[int, Contact]]:
    """
    Contacts worth pinging: from a source `needs_verification()` marks as
    risky, never contacted in any way yet - by a prior ping or by real
    outreach - and not the kind of mailbox that would never receive real
    outreach anyway. Checking `pune_ops@freightco-demo.co.in` costs a check for
    nothing: `mailbox_rank` already ranks operational aliases at 0 and
    `pending_contacts` never offers them, so verifying one first just spends
    quota a real compiled_list candidate could have used. The canary gate
    applies here too, for the same reason it applies to real sends: one ping
    per unproven domain, not one per contact.
    """
    from agents.list_hygiene import canary_filter

    settings = get_settings()
    init_db()
    query = """
        SELECT c.id AS contact_id, c.*
        FROM contacts c
        WHERE c.verified = 1
          AND c.retired_reason IS NULL
          AND NOT EXISTS (SELECT 1 FROM outreach o WHERE o.contact_id = c.id)
        ORDER BY c.confidence DESC LIMIT ?
    """
    with get_connection() as conn:
        rows = conn.execute(query, (limit * 6,)).fetchall()

    targeted = [
        row for row in rows
        if settings.email.needs_verification(row["source"] or "")
        and mailbox_rank(row["email"] or "", row["source"] or "") > 0
    ]
    released, _held = canary_filter(targeted)
    return [(row["contact_id"], row_to_contact(row)) for row in released[:limit]]


def store_verification_ping(contact_id: int, contact: Contact) -> int:
    init_db()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO outreach (contact_id, company, channel, subject, body,
                                  status, drafted_at, sender, kind)
            VALUES (?, ?, 'email', ?, ?, 'drafted', ?, 'secondary', 'verification')
            """,
            (
                contact_id, contact.company, VERIFICATION_SUBJECT, _ping_body(contact),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        return cursor.lastrowid


def draft_verification_batch(limit: int) -> list[int]:
    """Queue pings for up to `limit` unpinged, secondary-routed contacts."""
    return [
        store_verification_ping(contact_id, contact)
        for contact_id, contact in pending_verification_targets(limit)
    ]


def load_verification_pings(limit: int = 200) -> list[dict]:
    init_db()
    query = """
        SELECT o.id, o.company, o.subject, o.body,
               c.id AS contact_id, c.email, c.retired_reason
        FROM outreach o JOIN contacts c ON c.id = o.contact_id
        WHERE o.status = 'drafted' AND o.kind = 'verification'
        ORDER BY o.id LIMIT ?
    """
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(query, (limit,)).fetchall()]


def send_verification_pings(settings: Settings | None = None, sleeper=time.sleep) -> int:
    """
    Send queued pings through the secondary account only.

    Paced exactly like a real send - same per-account ramp, same spacing -
    because Gmail's abuse detection scores volume and velocity from a new
    account regardless of what the content says. A bounce is handled through
    the same `handle_send_failure` a real outreach failure would use: the
    contact is retired and its domain's other pending contacts are flagged,
    so evidence gathered by a ping protects the real send that comes later.
    """
    settings = settings or get_settings()
    if not settings.email.secondary.configured:
        print("\nNo secondary account configured - nothing to verify.")
        return 0

    quota = remaining_quota(settings, account="secondary")
    if quota <= 0:
        print(f"\n[secondary] daily limit reached ({sent_today(account='secondary')} sent today).")
        return 0

    sent = 0
    for ping in load_verification_pings():
        if sent >= quota:
            print(f"\n[secondary] daily limit reached after {sent} check(s).")
            break

        if ping["retired_reason"]:
            mark_failed(ping["id"], f"contact retired before check: {ping['retired_reason']}")
            continue

        wait_for_spacing(settings, sleeper=sleeper, account="secondary")

        contact = Contact(company=ping["company"], email=ping["email"], source="stored", channel="email")
        try:
            send_email(
                build_email(
                    contact, ping["subject"], ping["body"], settings,
                    attachment=None, account="secondary",
                ),
                settings, account="secondary",
            )
        except Exception as exc:
            mark_failed(ping["id"], str(exc))
            flagged = handle_send_failure(ping["email"], ping["contact_id"], str(exc))
            note = f" - retired, {flagged} sibling(s) flagged" if flagged else ""
            print(f"DEAD  {ping['email']}: {exc}{note}")
            continue

        mark_sent(ping["id"])
        sent += 1
        print(f"OK    {ping['email']} ({sent_today(account='secondary')} checked today)")

    return sent


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Draft and send cold outreach to discovered hiring contacts.",
        epilog=(
            "Drafting and sending are separate steps on purpose. Draft first, read what "
            "it wrote, then send. LinkedIn messages are always printed for you to send "
            "by hand."
        ),
    )
    parser.add_argument("--company", type=str, default=None, help="Limit to one company.")
    parser.add_argument("--limit", type=int, default=10, help="How many drafts to write.")
    parser.add_argument("--send", action="store_true", help="Send existing drafts.")
    parser.add_argument("--list", action="store_true", help="Show pending drafts and quota.")
    parser.add_argument(
        "--verify", action="store_true",
        help="Draft (or, with --send, send) deliverability pings via the secondary "
             "account for contacts that need checking before real outreach.",
    )
    parser.add_argument(
        "--yes", action="store_true", help="Skip the per-message confirmation when sending."
    )
    parser.add_argument(
        "--manual", action="store_true",
        help="Draft by hand: write one prompt for all pending contacts, paste the reply back.",
    )
    parser.add_argument(
        "--response", type=str, default=None,
        help="Path to the saved batch reply (used with --manual).",
    )
    args = parser.parse_args()

    settings = get_settings()

    accounts = ["primary", "secondary"] if settings.email.secondary.configured else ["primary"]

    if args.verify and args.send:
        sent = send_verification_pings(settings)
        print(f"\n{sent} check(s) sent via secondary. "
              f"{remaining_quota(settings, account='secondary')} left in today's quota.")
        return

    if args.verify:
        if not settings.email.secondary.configured:
            print("\nNo secondary account configured - nothing to verify.")
            return
        queued = draft_verification_batch(args.limit)
        print(f"\n{len(queued)} check(s) queued.")
        if queued:
            print("Send them with:     python -m agents.outreach_agent --verify --send")
        return

    if args.list:
        drafts = load_drafts(args.company)
        print(f"\n{len(drafts)} draft(s) pending.")
        for account in accounts:
            print(f"  [{account}] {sent_today(account=account)} sent today, "
                  f"{remaining_quota(settings, account=account)} left in quota")
        print()
        for draft in drafts:
            target = draft["email"] or draft["profile_url"]
            tag = f" via {draft['sender']}" if len(accounts) > 1 else ""
            print(f"  [{draft['channel']}] {draft['company']} -> {target}{tag}")
            print(f"      {draft['subject'] or draft['body'][:60]}")
        return

    if args.send:
        sent = send_drafts(args.company, settings, assume_yes=args.yes)
        remaining = ", ".join(
            f"{a}: {remaining_quota(settings, account=a)}" for a in accounts
        )
        print(f"\n{sent} message(s) sent. Left in today's quota - {remaining}.")
        return

    pending = pending_contacts(args.company, args.limit)

    if args.manual and args.response:
        stored, rejected = ingest_batch(
            Path(args.response).read_text(encoding="utf-8"), pending, settings
        )
        print(f"\n{len(stored)} draft(s) stored, {len(rejected)} rejected.")
        for problem in rejected:
            print(f"  rejected: {problem}")
        if stored:
            print("\nReview them with:   python -m agents.outreach_agent --list")
        return

    if args.manual:
        if not pending:
            print("\nNo contacts waiting for a message.")
            return
        request_path = settings.paths.output / "outreach_request.md"
        write_batch_request(pending, request_path, settings)
        print(f"\nStep 1 of 2 - prompt for {len(pending)} message(s) written to:")
        print(f"  {request_path}\n")
        print("Paste it into Claude, save the JSON reply, then run:")
        print("  python -m agents.outreach_agent --manual --response <reply.json>\n")
        return

    try:
        drafted = draft_all(args.company, args.limit, settings)
    except LLMUnavailable:
        # No CLI and no API key: manual mode is the working path, not an error.
        print("\nNo automatic Claude backend on this machine.")
        print(f"{describe_backend(settings)}\n")
        print("To draft these by hand right now:")
        print("  python -m agents.outreach_agent --manual")
        return

    print(f"\n{len(drafted)} draft(s) written.")
    if drafted:
        print("Review them with:   python -m agents.outreach_agent --list")
        print("Send them with:     python -m agents.outreach_agent --send")


if __name__ == "__main__":
    main()
