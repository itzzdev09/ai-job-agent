"""
LinkedIn-assisted recruiter discovery: the agent finds candidates, you decide.

Why this is assisted rather than automated
------------------------------------------
A generic careers@ inbox is a queue nobody owns, which is why it does not reply.
A named recruiter does. But LinkedIn's terms restrict automated access, and the
account at risk is the same one the job search depends on - losing it costs far
more than any single outreach gains.

So the split is deliberate: the agent does the tedious half (open the right
search, read what is on screen, work out which results look like hiring staff)
and stops. Nothing is stored, connected to, or messaged until you say yes to
that specific person. There is no bulk export, no profile crawling beyond the
results already displayed, and no attempt to get past a checkpoint - if
LinkedIn shows one, the agent stops and tells you.

What it collects is what the search results already show anyone logged in: a
name, a headline, and a profile URL. Emails are never guessed from names here;
a LinkedIn contact is reached by LinkedIn message.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote_plus

from config.logger import get_logger
from database.db import get_connection, init_db

from .contact_classifier import Classification, classify, rank_contacts

logger = get_logger(__name__)

# People search, filtered to the company. The agent reads this page; it does
# not page through hundreds of results.
PEOPLE_SEARCH = "https://www.linkedin.com/search/results/people/?keywords={query}"

EXTRACT_JS = """
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/in/"]').forEach(anchor => {
    const url = anchor.href.split('?')[0];
    if (!url.includes('/in/') || seen.has(url)) return;
    seen.add(url);
    const card = anchor.closest('li') || anchor.closest('div') || anchor.parentElement;
    const text = (card ? card.innerText : anchor.innerText) || '';
    out.push({ url: url, lines: text.split('\\n') });
  });
  return out;
}
"""


@dataclass
class RecruiterCandidate:
    """Someone the search surfaced, before you have approved them."""

    name: str
    headline: str
    profile_url: str
    company: str

    @property
    def classification(self) -> Classification:
        """What kind of contact this is. See agents/contact_classifier.py."""
        return classify(self.headline, company=self.company, name=self.name)

    @property
    def looks_like_hiring_staff(self) -> bool:
        """True if this person can actually move a hire forward."""
        return self.classification.is_contactable


def clean_profile_lines(lines: list[str]) -> list[str]:
    """Drop LinkedIn's repeated and decorative result-card lines."""
    cleaned: list[str] = []
    for line in lines:
        value = " ".join(line.split())
        lowered = value.lower()
        if not value or lowered in {"", "•", "·", "status is offline", "view profile"}:
            continue
        if lowered.startswith(("connect", "message", "follow", "· 1st", "· 2nd", "· 3rd")):
            continue
        if re.fullmatch(r"(1st|2nd|3rd|\d+(st|nd|rd|th))\s*(degree)?\s*(connection)?", lowered):
            continue
        if cleaned and value.lower() == cleaned[-1].lower():
            continue
        cleaned.append(value)
    return cleaned


def parse_candidate(lines: list[str], profile_url: str, company: str) -> RecruiterCandidate | None:
    """
    Read a name and headline out of a search result card.

    LinkedIn puts the name first and the headline immediately after, but pads
    both with connection degrees and status text, so the card is cleaned before
    position is trusted at all.
    """
    cleaned = clean_profile_lines(lines)
    if not cleaned:
        return None

    name = cleaned[0]
    # A name is a couple of words; anything longer is a headline that lost its name.
    if len(name.split()) > 5 or "@" in name:
        return None

    headline = cleaned[1] if len(cleaned) > 1 else ""
    return RecruiterCandidate(
        name=name, headline=headline, profile_url=profile_url, company=company
    )


def search_query(company: str) -> str:
    """People at `company` whose headline mentions hiring."""
    return f"{company} recruiter OR talent acquisition OR HR"


def find_candidates(company: str, page) -> list[RecruiterCandidate]:
    """
    Read recruiter candidates off the LinkedIn people search for a company.

    Returns everyone parsed, hiring-staff or not - the filtering decision is
    shown to the user rather than hidden, because a headline like "People &
    Culture" is a real recruiter that no keyword list will ever fully cover.
    """
    from agents.job_sources.browser_base import is_blocked_page
    from browser.page_session import goto, scroll_to_load

    url = PEOPLE_SEARCH.format(query=quote_plus(search_query(company)))
    if not goto(page, url):
        return []

    if is_blocked_page(page.content()):
        logger.warning(
            "LinkedIn is showing a checkpoint rather than results. Open the Chrome "
            "window and clear it yourself - the agent will not try to work around it."
        )
        return []

    scroll_to_load(page, rounds=2)

    try:
        raw = page.evaluate(EXTRACT_JS)
    except Exception as exc:
        logger.warning("Could not read the LinkedIn results page (%s)", exc)
        return []

    candidates = []
    for item in raw:
        candidate = parse_candidate(item.get("lines", []), item["url"], company)
        if candidate is not None:
            candidates.append(candidate)

    logger.info("%s: %d profile(s) on the results page", company, len(candidates))
    return candidates


def store_confirmed(candidate: RecruiterCandidate) -> bool:
    """
    Save a recruiter the user approved. Returns True if the row was new.

    Confidence is 0.8: a human confirmed the person is real and relevant, but
    a LinkedIn DM is a weaker channel than an address the company published
    for exactly this purpose, so it does not outrank `job_description`.
    """
    init_db()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO contacts (
                company, name, title, channel, email, profile_url,
                source, source_url, confidence, verified, discovered_at
            ) VALUES (?, ?, ?, 'linkedin', NULL, ?, 'linkedin', ?, 0.8, 1, ?)
            ON CONFLICT (company, profile_url) DO UPDATE SET
                name  = excluded.name,
                title = excluded.title
            """,
            (
                candidate.company, candidate.name, candidate.headline,
                candidate.profile_url, candidate.profile_url,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        return cursor.rowcount > 0


def review(candidates: list[RecruiterCandidate], assume_yes: bool = False) -> int:
    """
    Walk the user through candidates one at a time, storing only approved ones.

    Likely hiring staff are offered first so the useful ones come up while
    attention is fresh; the rest follow, because the keyword list will always
    miss some real recruiters.
    """
    from browser.page_session import confirm

    if not candidates:
        print("\nNo profiles read from the results page.")
        return 0

    # Contactable people first, best category first, so attention is spent on
    # founders and in-house recruiters before agency staff and long shots.
    ranked = rank_contacts([(candidate, candidate.classification) for candidate in candidates])
    contactable = [candidate for candidate, _ in ranked]
    rest = [candidate for candidate in candidates if candidate not in contactable]
    stored = 0

    print(f"\n{len(contactable)} worth contacting, {len(rest)} filtered out.")
    print("Approve each one you actually want to contact.\n")

    for candidate in contactable + rest:
        classification = candidate.classification
        print(f"  [{classification.category}] {candidate.name}")
        print(f"          {candidate.headline or '(no headline)'}")
        print(f"          {classification.explain()}")
        print(f"          {candidate.profile_url}")
        if confirm("          Save this contact?", assume_yes=assume_yes):
            if store_confirmed(candidate):
                stored += 1
                print("          saved\n")
            else:
                print("          already known\n")
        else:
            print("          skipped\n")

    return stored


def discover_on_linkedin(company: str, assume_yes: bool = False) -> int:
    """Open the search, show what it found, and store what the user approves."""
    from browser.page_session import LINKEDIN_LOGIN, browser_page, require_login

    with browser_page() as page:
        require_login(page, LINKEDIN_LOGIN)
        candidates = find_candidates(company, page)
        return review(candidates, assume_yes=assume_yes)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Find named hiring contacts on LinkedIn, with your confirmation.",
        epilog=(
            "Runs in your own logged-in Chrome window and stores only the people you "
            "approve. It never connects, messages, or applies from here."
        ),
    )
    parser.add_argument("--company", type=str, required=True, help="Company to search.")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Store every candidate without prompting. Skips the review step - use sparingly.",
    )
    args = parser.parse_args()

    logger.info("Searching LinkedIn for hiring contacts at %s", args.company)
    stored = discover_on_linkedin(args.company, assume_yes=args.yes)

    print(f"\n{stored} contact(s) saved for {args.company}.")
    if stored:
        print("Draft outreach to them with:")
        print(f'  python -m agents.outreach_agent --company "{args.company}"')


if __name__ == "__main__":
    main()
