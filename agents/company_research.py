"""
Company research for outreach personalisation.

The requirement is a "key finding" about each company that the candidate can
speak to. The danger in that requirement is the interesting part: a model asked
for an insight about a company it knows nothing about will produce one anyway,
fluently, and it will be wrong. An invented fact sent to that company's head of
HR is worse than a plain message - it is evidence the sender did not do the
thing they are claiming to have done.

So personalisation here is grounded, not generated:

1. Fetch the company's own pages - home, about, careers.
2. Keep readable sentences that actually say something about the business.
3. Hand those to the model as the *only* permitted source of company facts.
4. Check afterwards that the claim the model made appears in what was fetched.

A company whose site cannot be read gets no personalised claim at all. The
message still goes, written honestly about the candidate rather than falsely
about the employer, because "no personalisation" is a much cheaper failure than
"confidently wrong about your company".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin

from config.logger import get_logger

logger = get_logger(__name__)

PAGES = ("", "/about", "/about-us", "/company", "/careers", "/what-we-do")
TIMEOUT = 12
MAX_SENTENCES = 14

# Sentences that appear on every site and say nothing about this one.
BOILERPLATE = (
    "cookie", "privacy policy", "terms of service", "all rights reserved",
    "sign up", "log in", "subscribe", "newsletter", "contact us", "read more",
    "learn more", "click here", "javascript", "browser", "404", "loading",
)

# A usable sentence names what the business does or how it is doing.
SUBSTANCE = (
    "we ", "our ", "founded", "platform", "product", "customers", "clients",
    "serve", "build", "provide", "solution", "team", "mission", "help",
    "industry", "million", "billion", "growth", "leading", "specialis",
    "specializ", "offices", "employees", "technology", "data", "software",
)


@dataclass(frozen=True)
class Finding:
    """What a company's own site says about it."""

    company: str
    url: str
    sentences: tuple[str, ...]

    @property
    def usable(self) -> bool:
        return bool(self.sentences)

    def as_context(self, limit: int = 8) -> str:
        return "\n".join(f"- {s}" for s in self.sentences[:limit])

    def supports(self, claim: str, min_overlap: int = 3) -> bool:
        """
        True if a claim is grounded in what was fetched.

        Deliberately loose - the model paraphrases, so exact matching would
        reject good drafts - but it will not pass a claim built from words that
        never appeared on the company's site.
        """
        haystack = " ".join(self.sentences).lower()
        words = [w for w in re.findall(r"[a-z]{4,}", claim.lower()) if w not in _STOPWORDS]
        if not words:
            return False
        hits = sum(1 for word in set(words) if word in haystack)
        return hits >= min(min_overlap, len(set(words)))


_STOPWORDS = frozenset({
    "that", "this", "with", "from", "they", "their", "there", "your", "have",
    "which", "while", "would", "could", "about", "where", "been", "into",
    "company", "companies", "role", "team", "work", "working", "seems", "looks",
})


def _clean(text: str) -> list[str]:
    """Readable, substantive sentences from a page's text."""
    text = re.sub(r"\s+", " ", text)
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out = []
    for sentence in sentences:
        sentence = sentence.strip()
        if not (40 <= len(sentence) <= 260):
            continue
        lowered = sentence.lower()
        if any(word in lowered for word in BOILERPLATE):
            continue
        if not any(word in lowered for word in SUBSTANCE):
            continue
        out.append(sentence)
        if len(out) >= MAX_SENTENCES:
            break
    return out


def research(company: str, domain: str) -> Finding:
    """
    Read a company's own site. Returns an empty Finding if it cannot be read.

    Only the company's own domain is fetched - the address we are writing to -
    so this reads what an employer publishes about itself, nothing else.
    """
    import requests
    from bs4 import BeautifulSoup

    base = domain if domain.startswith("http") else f"https://{domain}"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; job-application-research)"}

    for path in PAGES:
        url = urljoin(base, path) if path else base
        try:
            response = requests.get(url, timeout=TIMEOUT, headers=headers)
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
                continue
            soup = BeautifulSoup(response.text, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            sentences = _clean(soup.get_text(" "))
            if len(sentences) >= 2:
                logger.info("%s: %d usable sentence(s) from %s", company, len(sentences), url)
                return Finding(company=company, url=url, sentences=tuple(sentences))
        except Exception as exc:
            logger.debug("%s: could not read %s (%s)", company, url, exc)
            continue

    logger.info("%s: site could not be read - no personalised claim will be made", company)
    return Finding(company=company, url="", sentences=())
