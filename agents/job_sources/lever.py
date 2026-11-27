"""
Lever job board connector.

Uses Lever's public postings API (api.lever.co/v0/postings) - the same
endpoint that powers embedded careers pages, so no login or scraping.
"""

from __future__ import annotations

from config.logger import get_logger

from .base import JobPosting, JobSource, strip_html

logger = get_logger(__name__)

API_TEMPLATE = "https://api.lever.co/v0/postings/{token}?mode=json"


class LeverSource(JobSource):
    name = "lever"

    def __init__(self, board_tokens: list[str], session=None) -> None:
        super().__init__(session)
        self.board_tokens = board_tokens

    def fetch(self) -> list[JobPosting]:
        postings: list[JobPosting] = []
        for token in self.board_tokens:
            data = self._get_json(API_TEMPLATE.format(token=token))
            if not isinstance(data, list):
                continue

            for job in data:
                categories = job.get("categories") or {}
                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=str(job.get("id", "")),
                        title=job.get("text", ""),
                        company=token,
                        url=job.get("hostedUrl", ""),
                        location=categories.get("location", "") or "",
                        remote_type=(job.get("workplaceType", "") or "").lower(),
                        description=strip_html(job.get("descriptionPlain") or job.get("description", "")),
                    )
                )
            logger.info("lever/%s: fetched %d postings", token, len(data))
        return postings
