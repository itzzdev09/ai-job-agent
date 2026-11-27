"""
Common contract for every job source.

Adding a new board means writing one subclass of JobSource - the search
agent, de-duplication, ranking, and storage all work unchanged. That keeps
the eight-plus sources in the spec from turning into eight bespoke pipelines.
"""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from config.logger import get_logger

logger = get_logger(__name__)

REQUEST_TIMEOUT_SECONDS = 30
USER_AGENT = "job-agent/0.1 (personal job search tool)"


@dataclass
class JobPosting:
    """
    A single job listing, normalized across every source.

    Field names mirror the `jobs` table so storage is a straight mapping.
    """

    source: str
    external_id: str
    title: str
    company: str
    url: str
    location: str = ""
    remote_type: str = ""
    description: str = ""
    salary_range: str = ""
    relevance_score: float = 0.0
    discovered_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )

    @property
    def dedup_key(self) -> tuple[str, str]:
        """Cross-source identity: the same role posted on two boards is one job."""
        return (self.company.strip().lower(), _normalize_title(self.title))


def _normalize_title(title: str) -> str:
    """Lowercase and strip punctuation/whitespace noise so near-identical titles collide."""
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", title.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def strip_html(raw: str) -> str:
    """
    Convert an HTML job description to readable plain text.

    Entities are decoded *before* tags are stripped, because Greenhouse serves
    its descriptions escaped (`&lt;p&gt;`). Unescaping last - as this did
    originally - turns those into real tags only after the tag-stripping pass
    has already run, so every description came through with its markup intact
    and every downstream reader (years-of-experience parsing, skill scoring,
    outreach prompts) was working on HTML soup.
    """
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)  # entities that were double-escaped
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


class JobSource(ABC):
    """Base class for a job board connector."""

    name: str = "unknown"

    def __init__(self, session: requests.Session | None = None) -> None:
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)

    @abstractmethod
    def fetch(self) -> list[JobPosting]:
        """Return every posting this source currently offers, unfiltered."""

    def _get_json(self, url: str) -> dict | list | None:
        """GET a JSON endpoint, returning None on any failure rather than raising.

        One dead board should never abort a whole search run.
        """
        try:
            response = self.session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            logger.warning("%s: request failed for %s (%s)", self.name, url, exc)
        except ValueError as exc:
            logger.warning("%s: invalid JSON from %s (%s)", self.name, url, exc)
        return None
