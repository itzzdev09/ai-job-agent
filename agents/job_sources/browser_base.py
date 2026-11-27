"""
Shared machinery for job boards that need a logged-in browser.

Greenhouse, Lever and Ashby publish JSON APIs; LinkedIn and Naukri do not, so
their listings have to be read off the rendered page. That difference drives
the whole design here:

- **The DOM is not an API.** Class names change without notice, so nothing is
  read through a single selector. Cards are found by the one thing that cannot
  change without breaking the site itself - the shape of a job URL - and the
  surrounding text is parsed as lines. When a board redesigns, discovery
  degrades to fewer fields rather than crashing.
- **Parsing is pure and tested.** The browser hands back raw text lines; every
  decision about which line is a company and which is a location happens in
  plain functions that tests can drive without a browser.
- **Volume is capped by config.** A role list crossed with a location list is
  hundreds of searches; the browser sources run a small explicit query set
  instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from config.logger import get_logger

from .base import JobPosting, JobSource

logger = get_logger(__name__)

# Text a board shows in place of results when it wants a human to intervene.
BLOCKED_MARKERS = (
    "unusual activity", "verify you are a human", "captcha", "security check",
    "please verify", "access denied", "you've been blocked",
)

# Card lines that are never a company or a location.
_NOISE_LINE = re.compile(
    r"^(promoted|easy apply|actively hiring|be an early applicant|new|"
    r"\d+\s+(applicants?|days?|hours?|weeks?|months?)\b.*|"
    r"posted.*|save|saved|apply|view job|hybrid|remote|on-site|onsite)$",
    re.IGNORECASE,
)

# "0-2 Yrs", "2-5 years", "Fresher"
EXPERIENCE_LINE = re.compile(r"^(fresher|\d{1,2}\s*-\s*\d{1,2}\s*(yrs?|years?)|\d{1,2}\+?\s*(yrs?|years?))",
                             re.IGNORECASE)

# A location line names a city, usually with a region after a comma. Indian
# boards also write "Hyderabad(Gachibowli)" and "Bangalore/Bengaluru".
_LOCATION_HINTS = (
    "india", "remote", "hybrid", "hyderabad", "bangalore", "bengaluru", "noida",
    "delhi", "gurgaon", "gurugram", "kolkata", "pune", "mumbai", "chennai",
    "telangana", "karnataka", "maharashtra", "west bengal", "uttar pradesh",
)


@dataclass
class RawCard:
    """A job card as the page gave it to us, before interpretation."""

    external_id: str
    url: str
    title: str
    lines: list[str]


def is_blocked_page(page_text: str) -> bool:
    """
    True if the board is showing a bot check rather than results.

    Must be given the page's *visible* text, never its raw HTML. Naukri and
    LinkedIn both embed a hidden zero-size reCAPTCHA iframe on every page as
    part of their ad stack:

        <iframe src="https://www.google.com/recaptcha/api2/aframe"
                width="0" height="0" style="display: none;">

    Matching "captcha" against the HTML therefore reports every healthy results
    page as blocked, which silently reduced both browser sources to zero
    postings while looking exactly like a real block.
    """
    lowered = page_text.lower()
    return any(marker in lowered for marker in BLOCKED_MARKERS)


def layout_warning(searches: int, cards: int, postings: int) -> str:
    """
    Why a whole run produced nothing, or "" if it didn't.

    One empty search is normal. Every search empty means the site has changed,
    and without saying so that looks exactly like a quiet day.
    """
    if not searches or postings:
        return ""
    if not cards:
        return (
            f"no job cards on any of {searches} search(es) - the page layout has "
            "probably changed and the selectors need updating"
        )
    return (
        f"found {cards} card(s) but could not read a title and company from any - "
        "the card layout has probably changed"
    )


def clean_lines(lines: list[str]) -> list[str]:
    """Drop badges, repeats, and empty lines from a card's text."""
    cleaned: list[str] = []
    for line in lines:
        value = " ".join(line.split())
        if not value or _NOISE_LINE.match(value):
            continue
        # Boards repeat the same string for screen readers; collapse it.
        if cleaned and value.lower() == cleaned[-1].lower():
            continue
        cleaned.append(value)
    return cleaned


def looks_like_location(line: str) -> bool:
    """True if a card line reads as a place rather than a company or a badge."""
    lowered = line.lower()
    if any(hint in lowered for hint in _LOCATION_HINTS):
        return True
    # "City, Region" with no corporate suffix is usually a location.
    return bool(re.match(r"^[A-Za-z .]+,\s*[A-Za-z .]+$", line)) and not re.search(
        r"\b(inc|ltd|llc|pvt|limited|technologies|solutions|systems|labs)\b", lowered
    )


def parse_card(card: RawCard) -> tuple[str, str]:
    """
    Work out (company, location) from a card's text lines.

    Boards order these differently and insert badges between them, so position
    alone is unreliable: the location is identified by what it looks like, and
    the company is the first remaining line that isn't the title.
    """
    lines = clean_lines(card.lines)
    title_normalized = " ".join(card.title.split()).lower()
    body = [line for line in lines if line.lower() != title_normalized]

    location = next((line for line in body if looks_like_location(line)), "")
    company = next(
        (line for line in body if line != location and not EXPERIENCE_LINE.match(line)),
        "",
    )
    return company, location


def remote_type_of(location: str, card_text: str) -> str:
    """Classify a posting as remote/hybrid/onsite from whatever the card says."""
    haystack = f"{location} {card_text}".lower()
    if "remote" in haystack or "work from home" in haystack:
        return "remote"
    if "hybrid" in haystack:
        return "hybrid"
    return "onsite" if location else ""


def to_posting(card: RawCard, source: str) -> JobPosting | None:
    """Turn a raw card into a JobPosting, or None if it lacks the essentials."""
    company, location = parse_card(card)
    title = " ".join(card.title.split())
    if not title or not company:
        logger.debug("%s: skipping card %s - no title/company parsed", source, card.external_id)
        return None

    return JobPosting(
        source=source,
        external_id=card.external_id,
        title=title,
        company=company,
        url=card.url,
        location=location,
        remote_type=remote_type_of(location, " ".join(card.lines)),
    )


class BrowserJobSource(JobSource):
    """
    Base for boards that must be read through the user's logged-in browser.

    Subclasses supply the search URL and the page-side extraction; everything
    about pacing, login checks, and posting construction is shared.
    """

    login_check = None  # set by subclasses to a LoginCheck

    def __init__(
        self,
        roles: list[str],
        locations: list[str],
        max_results_per_query: int = 25,
        session=None,
    ) -> None:
        super().__init__(session)
        self.roles = roles
        self.locations = locations
        self.max_results_per_query = max_results_per_query

    def search_url(self, role: str, location: str) -> str:
        raise NotImplementedError

    def extract_cards(self, page) -> list[RawCard]:
        raise NotImplementedError

    def fetch(self) -> list[JobPosting]:
        """
        Run every configured role x location search in the logged-in window.

        Searches are spaced by `browser.between_queries_seconds` on top of the
        per-navigation pause. A full run is therefore slow by design — the
        alternative is a burst that costs the user the account the whole
        project depends on.
        """
        import random
        import time

        from browser.page_session import browser_page, goto, require_login, scroll_to_load
        from config.settings import get_settings

        between = get_settings().browser.between_queries_seconds
        postings: list[JobPosting] = []
        queries = 0
        searches = 0
        cards_seen = 0

        with browser_page() as page:
            require_login(page, self.login_check)

            for role in self.roles:
                for location in self.locations:
                    # Breathe between searches, but never before the first one.
                    if queries:
                        time.sleep(between + random.uniform(0.0, between * 0.4))
                    queries += 1

                    url = self.search_url(role, location)
                    if not goto(page, url):
                        continue

                    # Visible text only - see is_blocked_page for why the raw
                    # HTML reports a false block on every page these two serve.
                    try:
                        visible = page.inner_text("body")
                    except Exception:
                        visible = ""

                    if visible and is_blocked_page(visible):
                        logger.warning(
                            "%s: showing a bot check instead of results (after %d "
                            "search(es) this run). Stopping this source - open the "
                            "Chrome window and clear it by hand.",
                            self.name, queries,
                        )
                        return postings

                    scroll_to_load(page)
                    cards = self.extract_cards(page)[: self.max_results_per_query]
                    searches += 1
                    cards_seen += len(cards)
                    found = [p for p in (to_posting(card, self.name) for card in cards) if p]
                    postings.extend(found)
                    logger.info(
                        "%s: '%s' in %s -> %d posting(s)", self.name, role, location, len(found)
                    )

        warning = layout_warning(searches, cards_seen, len(postings))
        if warning:
            logger.warning("%s: %s", self.name, warning)

        return postings
