"""
Naukri job discovery through the user's own logged-in window.

Naukri carries the bulk of India-specific fresher hiring - MIS, QA, support and
analyst roles that never reach the global ATS boards - which is exactly the
segment this project targets.

Its search URLs are slug-based (`/data-analyst-jobs-in-hyderabad`) with an
experience filter as a query parameter, so a fresher search is expressible
without driving the filter UI. Cards are found by the shape of a job link, for
the same reason as LinkedIn: the markup changes, the URL scheme does not.
"""

from __future__ import annotations

import re

from browser.page_session import NAUKRI_LOGIN
from config.logger import get_logger

from .browser_base import BrowserJobSource, RawCard

logger = get_logger(__name__)

# experience=0 is Naukri's "fresher" filter.
SEARCH_TEMPLATE = "https://www.naukri.com/{role}-jobs-in-{location}?experience=0"

EXTRACT_JS = """
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="job-listings-"]').forEach(anchor => {
    const href = anchor.href.split('?')[0];
    if (seen.has(href)) return;
    seen.add(href);
    const card = anchor.closest('article') || anchor.closest('div.srp-jobtuple-wrapper')
              || anchor.closest('div') || anchor.parentElement;
    const text = (card ? card.innerText : anchor.innerText) || '';
    out.push({
      url: href,
      title: (anchor.innerText || '').trim(),
      lines: text.split('\\n')
    });
  });
  return out;
}
"""

# Naukri ends every listing URL with the job id: ...-hyderabad-280725012345
_JOB_ID = re.compile(r"-(\d{6,})(?:$|\?)")


def slugify_for_url(value: str) -> str:
    """'Data Analyst' -> 'data-analyst', matching Naukri's URL scheme."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned or "jobs"


def job_id_from_url(url: str) -> str:
    """Naukri's own job id, falling back to the URL slug if the scheme changes."""
    match = _JOB_ID.search(url)
    return match.group(1) if match else url.rstrip("/").rsplit("/", 1)[-1]


class NaukriSource(BrowserJobSource):
    name = "naukri"
    login_check = NAUKRI_LOGIN

    def search_url(self, role: str, location: str) -> str:
        return SEARCH_TEMPLATE.format(
            role=slugify_for_url(role), location=slugify_for_url(location)
        )

    def extract_cards(self, page) -> list[RawCard]:
        try:
            raw = page.evaluate(EXTRACT_JS)
        except Exception as exc:
            logger.warning("naukri: could not read the results page (%s)", exc)
            return []

        return [
            RawCard(
                external_id=job_id_from_url(item["url"]),
                url=item["url"],
                title=item.get("title", ""),
                lines=item.get("lines", []),
            )
            for item in raw
        ]
