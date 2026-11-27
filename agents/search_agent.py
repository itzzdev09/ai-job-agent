"""
Job discovery agent: fetch -> filter -> de-duplicate -> rank -> store.

Why ranking is keyword-based rather than LLM-based
--------------------------------------------------
This stage sees every posting on every board - hundreds to thousands per
run. Scoring each one with an LLM would be slow, expensive, and
non-deterministic, which makes regressions impossible to test. Cheap
deterministic scoring here narrows the field; the expensive LLM reasoning is
spent later, on the shortlist, where it actually changes the outcome.

Seniority filtering matters for the same reason: applications to roles you
are not eligible for cost real daily quota. Filtering them out at discovery
means the daily target is spent on jobs that can actually convert.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import replace

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

from .job_sources import (
    ApifyGlassdoorSource,
    ApifyIndeedSource,
    ApifyLinkedInSource,
    ApifyNaukriSource,
    AshbySource,
    GreenhouseSource,
    JobPosting,
    JobSource,
    LeverSource,
    LinkedInSource,
    NaukriSource,
)

logger = get_logger(__name__)

# Titles above the target level. Applying to these burns daily quota for
# roles that will filter out an early-career candidate anyway.
_EARLY_CAREER_EXCLUSIONS = [
    "senior", "sr.", "staff", "principal", "lead", "director",
    "head of", "vp ", "vice president", "manager", "architect",
    "chief", "president", "distinguished", "fellow", "expert",
    # A named role type, not a level word - "Forward Deployed Engineer" is a
    # client-embedded, hybrid engineering-plus-consulting role that is not a
    # fresher position at any numbering, and several postings under it had no
    # stated years requirement for required_years() to catch instead.
    "forward deployed",
]
SENIORITY_EXCLUSIONS = {
    "fresher": _EARLY_CAREER_EXCLUSIONS,
    "entry": _EARLY_CAREER_EXCLUSIONS,
    "mid": ["director", "head of", "vp ", "vice president", "chief", "president"],
    "senior": [],
}

# A plain string match misses how Indian job boards actually write locations:
# "Secunderabad" and "Telangana" are Hyderabad; "NCR" spans Delhi/Noida/Gurgaon.
LOCATION_ALIASES: dict[str, list[str]] = {
    # Hyderabad is treated as the whole Telangana metro area.
    "hyderabad": [
        "hyderabad", "hyd", "secunderabad", "telangana",
        "hitech city", "hi-tech city", "gachibowli", "madhapur", "cyberabad",
    ],
    "bangalore": ["bangalore", "bengaluru", "karnataka", "whitefield", "koramangala"],
    "noida": ["noida", "greater noida", "ncr"],
    "delhi": ["delhi", "new delhi", "ncr", "delhi ncr"],
    "gurgaon": ["gurgaon", "gurugram", "ncr"],
    "kolkata": ["kolkata", "calcutta", "west bengal", "salt lake"],
    "remote": ["remote", "work from home", "wfh", "anywhere"],
}

# Matches "3+ years", "5-7 years", "minimum 4 years" in a job description.
_YEARS_PATTERN = re.compile(
    r"(\d{1,2})\s*(?:\+|\s*-\s*\d{1,2})?\s*(?:\+)?\s*years?", re.IGNORECASE
)

# Naukri bakes the experience band straight into the listing URL slug, e.g.
# ".../data-analyst-contactx-...-gurugram-bengaluru-5-to-7-years-270826926871".
# It's the one place the requirement is *always* present and machine-readable:
# scraped Naukri descriptions routinely put "5-7 Yrs" in a sidebar chip that
# never lands in the description text, so required_years() would see nothing
# and a fresher-only search would wave through a 5-7 year role. Found live
# 29 Aug 2026.
_NAUKRI_URL_YEARS_PATTERN = re.compile(r"(\d{1,2})-to-(\d{1,2})-years", re.IGNORECASE)

# Boards with public JSON APIs: no login, no browser, no ban risk.
SOURCE_CLASSES: dict[str, type[JobSource]] = {
    "greenhouse": GreenhouseSource,
    "lever": LeverSource,
    "ashby": AshbySource,
}

# Boards that must be read through the user's logged-in Chrome window. Kept
# separate because they cost a browser session and are the ones that can be
# rate-limited or blocked, so a run should be able to skip them entirely.
BROWSER_SOURCE_CLASSES: dict[str, type[JobSource]] = {
    "linkedin": LinkedInSource,
    "naukri": NaukriSource,
}

# LinkedIn/Naukri read through a hosted Apify Actor instead of the user's own
# session - no login, no browser, no account-ban exposure. Kept separate from
# both dicts above: unlike BROWSER_SOURCE_CLASSES these run on a
# `--no-browser` pass too, and unlike SOURCE_CLASSES they need an API token
# rather than a company board token.
APIFY_SOURCE_CLASSES: dict[str, type[JobSource]] = {
    "apify_linkedin": ApifyLinkedInSource,
    "apify_naukri": ApifyNaukriSource,
    "apify_glassdoor": ApifyGlassdoorSource,
    "apify_indeed": ApifyIndeedSource,
}


def build_sources(settings: Settings, use_browser: bool = True) -> list[JobSource]:
    """
    Instantiate the connectors that are both enabled and configured.

    `use_browser=False` drops the logged-in-browser sources, which is what a
    headless or unattended run wants: the API boards work anywhere, while
    LinkedIn and Naukri need a Chrome window a human has signed into.
    """
    sources: list[JobSource] = []
    browser_config = settings.job_search.browser_search

    for name in settings.job_search.sources:
        source_class = SOURCE_CLASSES.get(name)
        if source_class is not None:
            tokens = settings.job_search.ats_companies.get(name, [])
            if not tokens:
                logger.info("%s: no company board tokens configured, skipping", name)
                continue
            sources.append(source_class(tokens))
            continue

        apify_class = APIFY_SOURCE_CLASSES.get(name)
        if apify_class is not None:
            if not settings.apify_api_token:
                logger.info("%s: no Apify API token configured, skipping", name)
                continue
            if not browser_config.roles or not browser_config.locations:
                logger.info("%s: no search queries configured, skipping", name)
                continue
            sources.append(
                apify_class(
                    settings.apify_api_token,
                    browser_config.roles,
                    browser_config.locations,
                    browser_config.max_results_per_query,
                    **(
                        {"country": settings.job_search.country}
                        if apify_class is ApifyIndeedSource else {}
                    ),
                )
            )
            continue

        browser_class = BROWSER_SOURCE_CLASSES.get(name)
        if browser_class is None:
            # Wellfound is still unimplemented - see the README.
            continue
        if not use_browser or not browser_config.enabled:
            logger.info("%s: browser sources disabled for this run, skipping", name)
            continue
        if not browser_config.roles or not browser_config.locations:
            logger.info("%s: no browser search queries configured, skipping", name)
            continue
        sources.append(
            browser_class(
                browser_config.roles,
                browser_config.locations,
                browser_config.max_results_per_query,
            )
        )

    return sources


def matches_role(title: str, roles: list[str]) -> bool:
    """True if the title contains any configured role phrase."""
    lowered = title.lower()
    return any(role.lower() in lowered for role in roles)


# Company leveling systems ("SDE-IV", "Engineer III", "L5", "Level 4") are a
# seniority signal a word list can't catch - "Software Development Engineer -
# IV" contains none of _EARLY_CAREER_EXCLUSIONS, but IV is the fourth rung of
# a ladder a fresher starts at the bottom of. Caught directly: found live on
# 11 Aug 2026 when a 7-years-experience SDE-IV role reached the apply stage
# entirely on the strength of a title with no senior-sounding word in it.
_ROMAN_LEVEL = r"(?:ii|iii|iv|v|vi|vii|viii)"
_NUMBERED_LEVEL_PATTERN = re.compile(
    rf"\b(?:sde|sse|sdet|engineer|developer|analyst|consultant)[\s\-]*(?:{_ROMAN_LEVEL}|[3-9])\b"
    rf"|\b(?:l|level|p)[\s\-]?[3-9]\b",
    re.IGNORECASE,
)
# Roman numeral I/II and arabic 1/2 are the entry rungs of the same ladders
# ("Engineer II" is routinely a fresher-eligible title) and must not trip this.
_EARLY_LEVEL_PATTERN = re.compile(
    r"\b(?:sde|sse|sdet|engineer|developer|analyst|consultant)[\s\-]*(?:i|ii|1|2)\b",
    re.IGNORECASE,
)


def is_too_senior(title: str, experience_level: str) -> bool:
    lowered = f" {title.lower()} "
    if any(term in lowered for term in SENIORITY_EXCLUSIONS.get(experience_level, [])):
        return True
    if experience_level not in ("fresher", "entry"):
        return False
    if _EARLY_LEVEL_PATTERN.search(title):
        return False
    return bool(_NUMBERED_LEVEL_PATTERN.search(title))


def required_years(description: str, title: str = "", url: str = "") -> int:
    """
    Smallest years-of-experience figure demanded, or 0 if none.

    Takes the minimum rather than the maximum because "2-5 years" means the
    floor is 2 - a strong fresher is worth a shot at that, but not at "8+".

    Title, URL and description are scanned differently on purpose. Indian
    postings routinely put the requirement in the title itself
    ("Business Intelligence Engineer (2-4 years)"), where the word
    "experience" never appears - so any year figure in a title counts. Naukri
    puts it in the URL slug ("...-5-to-7-years-<id>"), always. In a
    description, only sentences that mention experience count, so "3 years of
    university" or "founded 5 years ago" don't trigger a false filter.
    """
    demands: list[int] = []

    for match in _YEARS_PATTERN.finditer(title.lower()):
        value = int(match.group(1))
        if 0 < value <= 20:
            demands.append(value)

    url_match = _NAUKRI_URL_YEARS_PATTERN.search(url or "")
    if url_match:
        low = int(url_match.group(1))
        if 0 <= low <= 20:
            demands.append(low)

    for sentence in re.split(r"[.\n;]", (description or "").lower()):
        if "experience" not in sentence and "exp." not in sentence:
            continue
        for match in _YEARS_PATTERN.finditer(sentence):
            value = int(match.group(1))
            if 0 < value <= 20:  # ignore absurd parses
                demands.append(value)

    return min(demands) if demands else 0


def exceeds_experience_ceiling(posting: JobPosting, settings: Settings) -> bool:
    """True if the posting demands more years than the candidate has."""
    years = required_years(posting.description, posting.title, posting.url)
    return years > settings.job_search.max_years_required


def is_still_a_fit(title: str, description: str, settings: Settings, url: str = "") -> bool:
    """
    Re-run the fit checks against a job already sitting in the database.

    `search()` only filters postings at discovery time, and `jobs` is
    append-only - a row stored before a filtering bug was fixed, or before a
    title pattern like "SDE-IV" or "Forward Deployed Engineer" was known to
    need excluding, sits there forever passing every later query that just
    checks `NOT IN applications`. This is the same fit test discovery uses,
    callable again at selection time so a fix here reaches every row already
    stored, not only postings discovered after the fix landed.
    """
    if not matches_role(title, settings.job_search.roles):
        return False
    if is_too_senior(title, settings.job_search.experience_level):
        return False
    if required_years(description, title, url) > settings.job_search.max_years_required:
        return False
    return True


def location_rank(location: str, preferences: list[str]) -> int | None:
    """
    Index of the best-matching preferred location, or None if no match.

    Lower is better, mirroring the ordering in config.
    """
    lowered = location.lower()
    for index, preference in enumerate(preferences):
        aliases = LOCATION_ALIASES.get(preference.lower(), [preference.lower()])
        if any(alias in lowered for alias in aliases):
            return index
    return None


def score_posting(posting: JobPosting, settings: Settings) -> float:
    """
    Relevance score in [0, 1]. Deliberately simple and explainable.

    Weights: role-title match dominates, then skill overlap in the
    description, then location preference.
    """
    score = 0.0
    title = posting.title.lower()
    description = posting.description.lower()

    if matches_role(posting.title, settings.job_search.roles):
        score += 0.5
        # An exact-ish title match beats an incidental substring hit.
        if any(title.strip().startswith(role.lower()) for role in settings.job_search.roles):
            score += 0.1

    skills = ["python", "sql", "machine learning", "pandas", "pytorch",
              "scikit-learn", "power bi", "postgresql", "data analysis", "etl"]
    hits = sum(1 for skill in skills if skill in description)
    score += min(hits / len(skills), 1.0) * 0.25

    preference = settings.job_search.remote_preference
    if preference != "any" and preference in f"{posting.remote_type} {posting.location}".lower():
        score += 0.05

    # Location weighting follows the configured order, so Hyderabad outranks
    # Noida outranks Kolkata without needing separate tuning constants.
    preferences = settings.job_search.locations
    if preferences:
        rank = location_rank(f"{posting.location} {posting.remote_type}", preferences)
        if rank is not None:
            score += 0.20 * (1 - rank / len(preferences))

    return round(min(score, 1.0), 3)


def deduplicate(postings: list[JobPosting]) -> list[JobPosting]:
    """Collapse the same company+role appearing on multiple boards, keeping the best score."""
    best: dict[tuple[str, str], JobPosting] = {}
    for posting in postings:
        key = posting.dedup_key
        if key not in best or posting.relevance_score > best[key].relevance_score:
            best[key] = posting
    return list(best.values())


def store(postings: list[JobPosting]) -> int:
    """Insert postings, ignoring ones already seen. Returns the number newly added."""
    init_db()
    inserted = 0
    with get_connection() as conn:
        for posting in postings:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    source, external_id, title, company, location, remote_type,
                    url, description, salary_range, relevance_score, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    posting.source, posting.external_id, posting.title, posting.company,
                    posting.location, posting.remote_type, posting.url, posting.description,
                    posting.salary_range, posting.relevance_score, posting.discovered_at,
                ),
            )
            inserted += cursor.rowcount
    return inserted


def search(settings: Settings | None = None, use_browser: bool = True) -> list[JobPosting]:
    """Run a full discovery pass and persist the results."""
    settings = settings or get_settings()

    raw: list[JobPosting] = []
    for source in build_sources(settings, use_browser=use_browser):
        try:
            raw.extend(source.fetch())
        except Exception as exc:
            # A board that is down, blocked, or signed out must not cost the
            # run the results from every other board. The API sources in
            # particular should still land when a browser source can't start.
            logger.warning("%s: source failed, continuing without it (%s)", source.name, exc)
    logger.info("Fetched %d raw postings", len(raw))

    role_matched = [
        posting for posting in raw
        if matches_role(posting.title, settings.job_search.roles)
        and not is_too_senior(posting.title, settings.job_search.experience_level)
    ]
    logger.info("%d postings match role and seniority filters", len(role_matched))

    fresher_eligible = [
        posting for posting in role_matched
        if not exceeds_experience_ceiling(posting, settings)
    ]
    logger.info(
        "%d remain after dropping postings demanding more than %d years",
        len(fresher_eligible), settings.job_search.max_years_required,
    )

    relevant = [
        replace(posting, relevance_score=score_posting(posting, settings))
        for posting in fresher_eligible
    ]

    unique = deduplicate(relevant)
    unique.sort(key=lambda p: p.relevance_score, reverse=True)
    logger.info("%d unique postings after de-duplication", len(unique))

    new_count = store(unique)
    logger.info("Stored %d new postings (%d already known)", new_count, len(unique) - new_count)
    return unique


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover jobs from configured sources.")
    parser.add_argument("--limit", type=int, default=15, help="How many top matches to print.")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Skip LinkedIn/Naukri (they need the logged-in Chrome window).",
    )
    args = parser.parse_args()

    results = search(use_browser=not args.no_browser)
    print(f"\nTop {min(args.limit, len(results))} matches:\n")
    for posting in results[: args.limit]:
        location = posting.location or "-"
        print(f"  [{posting.relevance_score:.2f}] {posting.title}")
        print(f"         {posting.company} | {location} | {posting.source}")


if __name__ == "__main__":
    main()
