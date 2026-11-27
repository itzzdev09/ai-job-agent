"""
LinkedIn job discovery through the user's own logged-in window.

Read-only: it opens the same search pages a person would, reads what is
rendered, and never applies, connects, or messages from here. LinkedIn's terms
restrict automated access, so this stays deliberately modest - a small set of
configured searches, paced navigation, and a hard stop the moment the site
shows a bot check rather than working around it.

The entry-level filter is applied in the URL (f_E=1,2) rather than after the
fact, so LinkedIn does the narrowing server-side and the agent reads fewer
pages to find the same jobs.
"""

from __future__ import annotations

from urllib.parse import quote_plus

from browser.page_session import LINKEDIN_LOGIN
from config.logger import get_logger

from .browser_base import BrowserJobSource, RawCard

logger = get_logger(__name__)

# f_E: 1 = internship, 2 = entry level. sortBy=DD puts newest first, which
# matters because a fresher applying on day one beats one applying on day ten.
SEARCH_TEMPLATE = (
    "https://www.linkedin.com/jobs/search/"
    "?keywords={role}&location={location}&f_E=1%2C2&sortBy=DD"
)

# Job ids are the one stable handle on the page: a card is found by its
# /jobs/view/<id> link, not by whatever the CSS classes are called this month.
EXTRACT_JS = """
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/jobs/view/"]').forEach(anchor => {
    const match = anchor.href.match(/\\/jobs\\/view\\/(\\d+)/);
    if (!match || seen.has(match[1])) return;
    seen.add(match[1]);
    const card = anchor.closest('li') || anchor.closest('div') || anchor.parentElement;
    const text = (card ? card.innerText : anchor.innerText) || '';
    out.push({
      id: match[1],
      url: 'https://www.linkedin.com/jobs/view/' + match[1] + '/',
      title: (anchor.innerText || '').trim(),
      lines: text.split('\\n')
    });
  });
  return out;
}
"""


class LinkedInSource(BrowserJobSource):
    name = "linkedin"
    login_check = LINKEDIN_LOGIN

    def search_url(self, role: str, location: str) -> str:
        return SEARCH_TEMPLATE.format(role=quote_plus(role), location=quote_plus(location))

    def extract_cards(self, page) -> list[RawCard]:
        try:
            raw = page.evaluate(EXTRACT_JS)
        except Exception as exc:
            logger.warning("linkedin: could not read the results page (%s)", exc)
            return []

        return [
            RawCard(
                external_id=item["id"],
                url=item["url"],
                title=item.get("title", ""),
                lines=item.get("lines", []),
            )
            for item in raw
        ]
