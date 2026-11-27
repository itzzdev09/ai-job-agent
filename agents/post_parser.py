"""
Turn a hiring post into something you can act on.

The gap this closes
-------------------
Indian startups mostly do not post to job boards. A twenty-person company in
Hyderabad hires by writing a LinkedIn post - "We're looking for a junior data
analyst, mail your CV to arjun@company.com" - and that opening exists nowhere
an ATS connector can see it. It is also the single best kind of lead in this
whole system: the address is published by the person doing the hiring,
explicitly asking to be written to, usually days before the role reaches a
board at all.

Two layers, on purpose
----------------------
1. **Deterministic extraction** for the things that must not be hallucinated -
   email addresses, phone numbers, deadlines, links. A model that invents a
   digit in an address sends your resume to a stranger, so these are read by
   regex from the literal post text and are guaranteed to appear in it.
2. **Model extraction** for the things that need reading comprehension - which
   company, which role, what they want, is this even a real opening. Then every
   field it returns is checked back against the post.

The second layer is also where the hard filtering happens. Feeds are full of
posts that look like openings and are not: people announcing they are looking
for work, recruiters advertising themselves, "comment 'interested'" engagement
bait, and courses selling placement guarantees. Acting on those wastes sends
and makes you look like a bot.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

from .llm import build_prompt, complete, parse_into

logger = get_logger(__name__)

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "parse_hiring_post.md"

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Indian mobile numbers, with or without +91 and separators.
PHONE_PATTERN = re.compile(r"(?:\+?91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}\b")
URL_PATTERN = re.compile(r"https?://[^\s<>\"')]+")

# Posts that are not openings, however much they look like one.
NOT_AN_OPENING = (
    # People announcing their own job hunt - the most common false positive.
    "open to work", "opentowork", "looking for a job", "looking for opportunities",
    "seeking opportunities", "i am looking for", "any leads", "kindly refer",
    "please refer me", "i got laid off", "was laid off", "my last working day",
    # Engagement bait and course selling.
    "comment interested", "comment 'interested'", "drop a comment", "like and share",
    "tag someone", "100% placement", "placement guarantee", "enroll now",
    "limited seats", "batch starting", "course fee", "certification program",
    "dm for details about our course",
)

# Phrases that mark a post as a genuine opening.
HIRING_MARKERS = (
    "we are hiring", "we're hiring", "hiring for", "now hiring", "urgently hiring",
    "job opening", "job openings", "we have an opening", "position open",
    "looking for a", "looking to hire", "immediate opening", "vacancy",
    "join our team", "apply now", "share your cv", "share your resume",
    "send your cv", "send your resume", "mail your cv", "mail your resume",
    "drop your resume", "dm your resume",
)


class ParsedPost(BaseModel):
    """What the model reads out of a hiring post."""

    is_opening: bool = Field(description="True only if this post advertises a real, current job opening.")
    company: str = Field(default="", description="Hiring company. Empty if not stated.")
    role: str = Field(default="", description="Job title as written in the post.")
    location: str = Field(default="", description="Location or 'Remote'. Empty if not stated.")
    experience_required: str = Field(default="", description="Experience asked for, verbatim.")
    skills: list[str] = Field(default_factory=list, description="Skills named in the post.")
    apply_instructions: str = Field(default="", description="How they ask you to apply.")
    reason: str = Field(description="One sentence: why this is or is not a real opening.")


@dataclass
class HiringPost:
    """A hiring post plus everything extracted from it."""

    text: str
    source: str = "linkedin_post"          # linkedin_post | pasted
    external_id: str = ""
    url: str = ""
    posted_by: str = ""
    posted_by_profile: str = ""
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    parsed: ParsedPost | None = None
    discovered_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    @property
    def contact_email(self) -> str:
        """The address to write to, if the poster published one."""
        return self.emails[0] if self.emails else ""

    @property
    def is_actionable(self) -> bool:
        """A post is worth acting on only if it is a real opening we can respond to."""
        if self.parsed is None or not self.parsed.is_opening:
            return False
        return bool(self.contact_email or self.url or self.posted_by_profile)


# ---------- layer 1: deterministic extraction ----------

def extract_emails(text: str) -> list[str]:
    """
    Addresses literally present in the post, de-duplicated, order preserved.

    Read by regex rather than by the model because this is the field that must
    never be invented: a hallucinated character sends a resume to a stranger.
    """
    seen: set[str] = set()
    found: list[str] = []
    for raw in EMAIL_PATTERN.findall(text):
        email = raw.strip().lower().rstrip(".,;:")
        if email not in seen:
            seen.add(email)
            found.append(email)
    return found


def extract_phones(text: str) -> list[str]:
    """Indian mobile numbers in the post, normalized to digits."""
    seen: set[str] = set()
    found: list[str] = []
    for raw in PHONE_PATTERN.findall(text):
        digits = re.sub(r"\D", "", raw)[-10:]
        if len(digits) == 10 and digits not in seen:
            seen.add(digits)
            found.append(digits)
    return found


def extract_links(text: str) -> list[str]:
    """Application links in the post."""
    return list(dict.fromkeys(URL_PATTERN.findall(text)))


def looks_like_opening(text: str) -> bool:
    """
    Cheap pre-filter before spending a model call.

    Disqualifiers win over hiring phrases: "I was laid off, looking for
    opportunities, any leads appreciated" contains none of the hiring markers
    by accident but plenty of posts contain both, and in those the person is
    the candidate, not the employer.
    """
    lowered = " ".join(text.lower().split())
    if any(marker in lowered for marker in NOT_AN_OPENING):
        return False
    return any(marker in lowered for marker in HIRING_MARKERS)


def scan(text: str, **overrides) -> HiringPost:
    """Run the deterministic layer over a post. No model call, no network."""
    post = HiringPost(
        text=text,
        emails=extract_emails(text),
        phones=extract_phones(text),
        links=extract_links(text),
        **overrides,
    )
    return post


# ---------- layer 2: model extraction, then verification ----------

# Words carried along with a skill name that say nothing about whether the
# skill itself was in the post.
_SKILL_NOISE = {
    "and", "or", "with", "for", "the", "a", "an", "in", "of", "to", "using",
    "experience", "knowledge", "skills", "strong", "good", "basic", "solid",
    "comfortable", "familiarity", "hands", "on", "plus", "etc", "any", "tools",
}


def verify_against_post(parsed: ParsedPost, text: str) -> list[str]:
    """
    Check the model's reading against the literal post.

    Anything it claims should be traceable to the text: a fabricated role
    produces a cover email describing a job the reader never advertised.

    Names and titles are matched contiguously, because they are proper nouns
    quoted from the post - "Zylo Analytics" appears as those words in that
    order or it was invented. Skills are matched word by word instead. A post
    saying "Solid SQL - comfortable writing joins and window functions" is
    faithfully read as "SQL (joins, window functions)", and demanding that
    exact string appear verbatim rejects a correct answer and silently drops a
    real opening. Every significant word must still come from the post, so
    "Kubernetes" is caught exactly as before.
    """
    problems: list[str] = []
    squashed_post = re.sub(r"[^a-z0-9]+", "", text.lower())
    post_words = set(re.findall(r"[a-z0-9]+", text.lower()))

    def appears_contiguously(value: str) -> bool:
        squashed = re.sub(r"[^a-z0-9]+", "", value.lower())
        return bool(squashed) and squashed in squashed_post

    def words_all_present(value: str) -> bool:
        tokens = [
            token for token in re.findall(r"[a-z0-9]+", value.lower())
            if token not in _SKILL_NOISE
        ]
        return bool(tokens) and all(token in post_words for token in tokens)

    if parsed.company and not appears_contiguously(parsed.company):
        problems.append(f"company {parsed.company!r} does not appear in the post")
    if parsed.role and not appears_contiguously(parsed.role):
        problems.append(f"role {parsed.role!r} does not appear in the post")

    for skill in parsed.skills:
        if not (appears_contiguously(skill) or words_all_present(skill)):
            problems.append(f"skill {skill!r} does not appear in the post")

    return problems


def parse_post(post: HiringPost, settings: Settings | None = None) -> HiringPost:
    """
    Read a post with the model, then verify every claim against the text.

    A post that fails the cheap pre-filter never reaches the model at all.
    """
    settings = settings or get_settings()

    if not looks_like_opening(post.text):
        post.parsed = ParsedPost(
            is_opening=False,
            reason="No hiring language, or the post is someone looking for work.",
        )
        return post

    parsed = complete(
        PROMPT_PATH.read_text(encoding="utf-8"), post.text, ParsedPost, settings
    )

    problems = verify_against_post(parsed, post.text)
    if problems:
        for problem in problems:
            logger.warning("Post parse rejected: %s", problem)
        parsed.is_opening = False
        parsed.reason = f"Failed verification: {problems[0]}"

    post.parsed = parsed
    return post


# ---------- storage ----------

def store_post(post: HiringPost) -> int | None:
    """
    Save an actionable post as a job row, and its address as a contact.

    Returns the job id, or None if the post was not actionable. The published
    address is stored at the highest confidence in the system: the person doing
    the hiring wrote it down and asked to be mailed.
    """
    if not post.is_actionable or post.parsed is None:
        return None

    init_db()
    external_id = post.external_id or f"post_{abs(hash(post.text)) % (10 ** 12)}"

    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO jobs (
                source, external_id, title, company, location, remote_type, url,
                description, salary_range, relevance_score, discovered_at,
                kind, post_text, posted_by, posted_by_profile, contact_email,
                apply_instructions
            ) VALUES (?, ?, ?, ?, ?, '', ?, ?, '', ?, ?, 'social_post', ?, ?, ?, ?, ?)
            """,
            (
                post.source, external_id, post.parsed.role or "Opening",
                post.parsed.company or post.posted_by or "Unknown",
                post.parsed.location, post.url, post.text, 0.0, post.discovered_at,
                post.text, post.posted_by, post.posted_by_profile,
                post.contact_email, post.parsed.apply_instructions,
            ),
        )
        if cursor.rowcount == 0:
            row = conn.execute(
                "SELECT id FROM jobs WHERE source = ? AND external_id = ?",
                (post.source, external_id),
            ).fetchone()
            return row["id"] if row else None
        job_id = cursor.lastrowid

        if post.contact_email:
            conn.execute(
                """
                INSERT INTO contacts (
                    company, name, title, channel, email, profile_url, source,
                    source_url, confidence, verified, job_id, discovered_at
                ) VALUES (?, ?, '', 'email', ?, ?, 'social_post', ?, 0.95, 1, ?, ?)
                ON CONFLICT (company, email) DO UPDATE SET
                    confidence = MAX(contacts.confidence, excluded.confidence),
                    job_id     = COALESCE(contacts.job_id, excluded.job_id)
                """,
                (
                    post.parsed.company or post.posted_by or "Unknown",
                    post.posted_by or None, post.contact_email,
                    post.posted_by_profile or None, post.url,
                    job_id, post.discovered_at,
                ),
            )

    logger.info(
        "Stored opening: %s at %s (%s)",
        post.parsed.role, post.parsed.company, post.contact_email or "no email",
    )
    return job_id


def ingest_text(text: str, source: str = "pasted", settings: Settings | None = None) -> HiringPost:
    """Parse and store a post from any platform. The paste path uses this."""
    post = parse_post(scan(text, source=source), settings)
    if post.is_actionable:
        store_post(post)
    return post


# ---------- manual mode, for running without an API key ----------

def write_manual_request(post: HiringPost, path: Path) -> Path:
    """
    Write a ready-to-paste prompt so a post can be parsed by hand.

    Mirrors `tailor_agent --manual`: the model call moves out of the pipeline,
    every guardrail stays in it. The pasted reply still goes through the same
    verification against the post text, so a hand-run parse cannot introduce a
    company or a skill the post never mentioned.
    """
    body = "\n".join([
        "# Hiring post parse request",
        "",
        "Paste everything below into Claude, then save its JSON reply and pass it",
        "back with `--manual --response <file>`.",
        "",
        "---",
        "",
        build_prompt(PROMPT_PATH.read_text(encoding="utf-8"), f"## The post\n\n{post.text}",
                     ParsedPost),
    ])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def parse_manual_response(raw: str) -> ParsedPost:
    """Parse a hand-pasted reply, tolerating fences and surrounding prose."""
    return parse_into(raw, ParsedPost)


def ingest_manual(text: str, response: str, source: str = "pasted") -> HiringPost:
    """Apply a hand-obtained parse, with the same verification as the API path."""
    post = scan(text, source=source)
    parsed = parse_manual_response(response)

    problems = verify_against_post(parsed, post.text)
    if problems:
        for problem in problems:
            logger.warning("Post parse rejected: %s", problem)
        parsed.is_opening = False
        parsed.reason = f"Failed verification: {problems[0]}"

    post.parsed = parsed
    if post.is_actionable:
        store_post(post)
    return post


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Parse a hiring post into a job opening and a contact.",
        epilog=(
            "Works with any post you can copy: LinkedIn, Instagram, Threads, "
            "WhatsApp groups, Telegram channels. Paste it and the agent does the rest."
        ),
    )
    parser.add_argument("--file", type=str, help="File containing the post text.")
    parser.add_argument("--text", type=str, help="The post text itself.")
    parser.add_argument(
        "--manual", action="store_true",
        help="Run without an API key: emit a prompt file, then accept a pasted reply.",
    )
    parser.add_argument(
        "--response", type=str, default=None,
        help="Path to the saved model reply (used with --manual).",
    )
    args = parser.parse_args()

    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.text:
        text = args.text
    else:
        print("Paste the post, then press Ctrl+Z (Windows) or Ctrl+D and Enter:\n")
        import sys

        text = sys.stdin.read()

    if not text.strip():
        raise SystemExit("No post text given.")

    if args.manual and not args.response:
        settings = get_settings()
        request_path = settings.paths.output / "post_parse_request.md"
        write_manual_request(scan(text), request_path)
        print(f"\nStep 1 of 2 - prompt written to:\n  {request_path}\n")
        print("Paste its contents into Claude, save the JSON reply, then run:\n")
        print("  python -m agents.post_parser --file <post.txt> --manual --response <reply.json>\n")
        return

    if args.manual:
        post = ingest_manual(text, Path(args.response).read_text(encoding="utf-8"))
    else:
        post = ingest_text(text)
    parsed = post.parsed

    print()
    if parsed is None or not parsed.is_opening:
        reason = parsed.reason if parsed else "could not be parsed"
        print(f"Not a usable opening: {reason}")
        return

    print(f"  Role:     {parsed.role or '-'}")
    print(f"  Company:  {parsed.company or '-'}")
    print(f"  Location: {parsed.location or '-'}")
    print(f"  Wants:    {parsed.experience_required or '-'}")
    if parsed.skills:
        print(f"  Skills:   {', '.join(parsed.skills)}")
    print(f"  Apply:    {parsed.apply_instructions or '-'}")
    print(f"  Email:    {post.contact_email or '(none published)'}")

    if not post.is_actionable:
        print("\n  No way to respond - no email, link, or profile in the post.")
        return

    print("\nStored. Next:")
    print("  python -m agents.outreach_agent --company " f'"{parsed.company}"')


if __name__ == "__main__":
    main()
