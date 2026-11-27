"""
Ashby job board connector.

Uses Ashby's public posting API (api.ashbyhq.com/posting-api/job-board),
published for embedding careers pages - no login or scraping required.
"""

from __future__ import annotations

from config.logger import get_logger

from .base import JobPosting, JobSource, strip_html

logger = get_logger(__name__)

API_TEMPLATE = "https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true"


class AshbySource(JobSource):
    name = "ashby"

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
                compensation = job.get("compensation") or {}
                summary = compensation.get("compensationTierSummary") or ""

                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=str(job.get("id", "")),
                        title=job.get("title", ""),
                        company=token,
                        url=job.get("jobUrl", ""),
                        location=job.get("location", "") or "",
                        remote_type="remote" if job.get("isRemote") else "",
                        description=strip_html(job.get("descriptionHtml", "")),
                        salary_range=summary,
                    )
                )
            logger.info("ashby/%s: fetched %d postings", token, len(jobs))
        return postings
