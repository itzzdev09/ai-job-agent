"""
Find hiring posts in the LinkedIn content search.

This is the channel the rest of the pipeline cannot see. A startup that never
touches Greenhouse still writes "we need a junior analyst, mail me at
arjun@company.com" into a post, and that opening is live days before it reaches
any board - often it never does.

Reading is done through the content search in the user's own logged-in window,
the same pages a person browsing for "hiring data analyst Hyderabad" would see.
Volume is deliberately small: a handful of configured queries, paced
navigation, and a stop the moment LinkedIn shows a checkpoint. Each post found
goes through the same parser and the same verification as a pasted one, so a
post that turns out to be someone's job-hunt announcement is discarded before
it can cost a send.

Instagram and Threads are not read here. Meta's terms prohibit automated
collection and enforce it aggressively, and for technical roles in India the
volume is a fraction of LinkedIn's. Posts from those platforms - and from the
WhatsApp and Telegram groups where a lot of this actually circulates - go
through `python -m agents.post_parser`, which parses anything you paste and
carries no automation risk at all.
"""

from __future__ import annotations

import argparse
import re
from urllib.parse import quote_plus

from config.logger import get_logger
from config.settings import Settings, get_settings

from .post_parser import HiringPost, parse_post, scan, store_post

logger = get_logger(__name__)

# Content search, newest first: a three-week-old opening is usually filled.
CONTENT_SEARCH = (
    "https://www.linkedin.com/search/results/content/"
    "?keywords={query}&sortBy=%22date_posted%22"
)

# Posts are read whole - the extraction needs the full text, since the address
# is usually in the last line, after the requirements.
#
# Found structurally, never by class name. LinkedIn's content search now ships
# build-hashed classes ("_5d460f9c", "_7320b751") that change on every deploy,
# so every class-based selector this used to rely on silently returned zero
# posts. What does not change is that each result is announced by a heading
# reading "Feed post" for screen readers - removing that would break their own
# accessibility - so the anchor is that heading, and the post is the nearest
# ancestor big enough to hold a body.
EXTRACT_JS = """
() => {
  const out = [];
  const seen = new Set();

  const headings = [...document.querySelectorAll('h1, h2, h3, [role="heading"]')]
    .filter(h => /^(feed post|post)$/i.test((h.innerText || '').trim()));

  headings.forEach(heading => {
    // Walk up to the first ancestor carrying a real body, not just the header.
    let node = heading.parentElement;
    for (let hops = 0; node && hops < 8; hops++, node = node.parentElement) {
      if ((node.innerText || '').trim().length >= 200) break;
    }
    if (!node) return;

    const text = (node.innerText || '').trim();
    if (text.length < 80 || seen.has(text)) return;
    seen.add(text);

    const link = node.querySelector('a[href*="/posts/"], a[href*="/feed/update/"]');
    const authorLink = node.querySelector('a[href*="/in/"]');
    // The author's name is the first non-empty line after the "Feed post" label.
    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
    const labelIndex = lines.findIndex(l => /^(feed post|post)$/i.test(l));
    const author = labelIndex >= 0 && lines[labelIndex + 1] ? lines[labelIndex + 1] : '';

    out.push({
      text: text,
      urn: node.getAttribute('data-urn') || '',
      url: link ? link.href.split('?')[0] : '',
      author: author,
      authorProfile: authorLink ? authorLink.href.split('?')[0] : ''
    });
  });

  return out;
}
"""


def build_queries(settings: Settings) -> list[str]:
    """
    Search phrases that surface hiring posts for the configured roles.

    Phrased the way people actually write these posts rather than the way a job
    board titles them - "hiring data analyst" finds the post, "Data Analyst II"
    finds nothing.
    """
    browser_search = settings.job_search.browser_search
    queries: list[str] = []
    for role in browser_search.roles:
        for location in browser_search.locations:
            if location.lower() == "remote":
                queries.append(f"hiring {role} remote")
            else:
                queries.append(f"hiring {role} {location}")
    return queries


def post_id(item: dict) -> str:
    """A stable id for a post, so the same one isn't ingested twice."""
    urn = item.get("urn") or ""
    if urn:
        return urn
    url = item.get("url") or ""
    match = re.search(r"(?:activity[-:])(\d+)", url)
    if match:
        return f"urn:li:activity:{match.group(1)}"
    return f"text_{abs(hash(item.get('text', ''))) % (10 ** 12)}"


def read_posts(page, query: str) -> list[HiringPost]:
    """Read the content-search results for one query into scanned posts."""
    from agents.job_sources.browser_base import is_blocked_page
    from browser.page_session import goto, scroll_to_load

    url = CONTENT_SEARCH.format(query=quote_plus(query))
    if not goto(page, url):
        return []

    if is_blocked_page(page.content()):
        logger.warning(
            "LinkedIn is showing a checkpoint instead of results. Stopping - clear it "
            "yourself in the Chrome window."
        )
        return []

    scroll_to_load(page, rounds=3)

    try:
        raw = page.evaluate(EXTRACT_JS)
    except Exception as exc:
        logger.warning("Could not read the content search for %r (%s)", query, exc)
        return []

    posts = [
        scan(
            item["text"],
            source="linkedin_post",
            external_id=post_id(item),
            url=item.get("url", ""),
            posted_by=item.get("author", ""),
            posted_by_profile=item.get("authorProfile", ""),
        )
        for item in raw
    ]
    logger.info("%r: %d post(s) on the results page", query, len(posts))
    return posts


def discover_posts(
    settings: Settings | None = None, max_queries: int = 6, parse: bool = True
) -> list[HiringPost]:
    """
    Search LinkedIn for hiring posts, parse them, and store the real openings.

    Parsing costs a model call per post that clears the cheap pre-filter, so
    the filter does the bulk of the work: most of what a hiring search returns
    is people announcing their own job hunt.
    """
    from browser.page_session import LINKEDIN_LOGIN, browser_page, require_login

    settings = settings or get_settings()
    queries = build_queries(settings)[:max_queries]
    if not queries:
        logger.info("No browser search queries configured - nothing to search for.")
        return []

    found: list[HiringPost] = []
    with browser_page() as page:
        require_login(page, LINKEDIN_LOGIN)
        for query in queries:
            found.extend(read_posts(page, query))

    # De-duplicate: the same post shows up across overlapping queries.
    unique: dict[str, HiringPost] = {}
    for post in found:
        unique.setdefault(post.external_id, post)
    logger.info("%d unique post(s) from %d quer(ies)", len(unique), len(queries))

    if not parse:
        return list(unique.values())

    openings: list[HiringPost] = []
    for post in unique.values():
        parsed = parse_post(post, settings)
        if parsed.is_actionable:
            store_post(parsed)
            openings.append(parsed)

    logger.info("%d real opening(s) out of %d post(s)", len(openings), len(unique))
    return openings


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Find hiring posts on LinkedIn and turn them into openings.",
        epilog=(
            "For Instagram, Threads, WhatsApp or Telegram posts, paste them into "
            "`python -m agents.post_parser` instead - same parsing, no scraping."
        ),
    )
    parser.add_argument(
        "--max-queries", type=int, default=6, help="How many search phrases to run."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Read posts without parsing or storing them (no model calls).",
    )
    args = parser.parse_args()

    posts = discover_posts(max_queries=args.max_queries, parse=not args.dry_run)

    if args.dry_run:
        print(f"\n{len(posts)} post(s) read. Nothing parsed or stored.")
        return

    print(f"\n{len(posts)} real opening(s) found and stored.\n")
    for post in posts:
        parsed = post.parsed
        if parsed is None:
            continue
        print(f"  {parsed.role or 'Opening'} at {parsed.company or post.posted_by or '?'}")
        print(f"      {parsed.location or 'location not stated'} | "
              f"{post.contact_email or 'no email published'}")

    if posts:
        print("\nDraft outreach for all of them with:")
        print("  python -m agents.outreach_agent")


if __name__ == "__main__":
    main()
