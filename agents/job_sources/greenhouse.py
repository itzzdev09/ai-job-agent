"""
Greenhouse job board connector.

Uses the public board API (boards-api.greenhouse.io) that Greenhouse
publishes for exactly this purpose - no login, no scraping, no bot
detection, and no risk to your accounts.
"""

from __future__ import annotations

from config.logger import get_logger

from .base import JobPosting, JobSource, strip_html

logger = get_logger(__name__)

API_TEMPLATE = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"


class GreenhouseSource(JobSource):
    name = "greenhouse"

    def __init__(self, board_tokens: list[str], session=None) -> None:
        super().__init__(session)
        self.board_tokens = board_tokens

    def fetch(self) -> list[JobPosting]:
        postings: list[JobPosting] = []
        for token in self.board_tokens:
            data = self._get_json(API_TEMPLATE.format(token=token))
            if not isinstance(data, dict):
                continue

            jobs = data.get("jobs", [])
            for job in jobs:
                offices = job.get("offices") or []
                location = (job.get("location") or {}).get("name", "")
                if not location and offices:
                    location = offices[0].get("name", "")

                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=str(job.get("id", "")),
                        title=job.get("title", ""),
                        company=token,
                        url=job.get("absolute_url", ""),
                        location=location,
                        description=strip_html(job.get("content", "")),
                    )
                )
            logger.info("greenhouse/%s: fetched %d postings", token, len(jobs))
        return postings
