"""
Apify-powered job discovery for LinkedIn and Naukri.

The browser-based LinkedInSource/NaukriSource read the user's own logged-in
session, which is exactly why they carry rate-limit and account-ban risk and
why they are skipped on a `--no-browser` run. These sources instead run a
hosted Apify Actor against each board's public search results - no login, no
browser, no exposure of the user's own account - so they work on every run,
including an unattended scheduled one where Chrome may not be up yet.

They complement rather than replace the browser sources: those catch whatever
is live in the user's own feed and personalized results; these catch whatever
volume the Actor is asked for, on a schedule that doesn't depend on Chrome
being open.

Uses Apify's `run-sync-get-dataset-items` endpoint, which blocks until the
Actor finishes and returns the dataset directly - no separate poll-and-fetch
step, at the cost of the HTTP call staying open for the run's duration.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from config.logger import get_logger

from .base import JobPosting, JobSource, strip_html

logger = get_logger(__name__)

RUN_SYNC_TEMPLATE = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
# Actor runs take longer than a normal API call - a search across several
# roles x locations can each take upward of a minute.
RUN_TIMEOUT_SECONDS = 180

# Queries used to run one at a time - a full roles x locations sweep across
# LinkedIn/Naukri/Glassdoor could take 15-20 minutes serialized, most of it
# spent waiting on one Actor run before the next could even start. Each query
# is just a blocking HTTP call, so a thread pool is enough; capped rather
# than unbounded so a big roles x locations grid doesn't fire dozens of
# Actor runs at Apify simultaneously and trip its own rate limits.
MAX_CONCURRENT_QUERIES = 6

LINKEDIN_ACTOR = "curious_coder~linkedin-jobs-scraper"
NAUKRI_ACTOR = "valig~naukri-jobs-scraper"
GLASSDOOR_ACTOR = "valig~glassdoor-jobs-scraper"
INDEED_ACTOR = "valig~indeed-jobs-scraper"


def _run_actor(session: requests.Session, actor: str, api_token: str, run_input: dict) -> list[dict]:
    """POST an Actor run and return its dataset items, or [] on any failure.

    One failed query (bad input, Actor error, rate limit) must not cost the
    rest of the run - the same never-raise contract every other source here
    follows.
    """
    try:
        response = session.post(
            RUN_SYNC_TEMPLATE.format(actor=actor),
            params={"token": api_token},
            json=run_input,
            timeout=RUN_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []
    except requests.RequestException as exc:
        logger.warning("apify/%s: run failed (%s)", actor, exc)
        return []
    except ValueError as exc:
        logger.warning("apify/%s: invalid JSON in response (%s)", actor, exc)
        return []


def _run_queries(
    session: requests.Session,
    actor: str,
    api_token: str,
    queries: list[tuple[str, str, dict]],
) -> list[tuple[str, str, list[dict]]]:
    """
    Run a batch of (role, location, run_input) queries against one Actor
    concurrently, up to MAX_CONCURRENT_QUERIES at a time. Same never-raise
    contract as _run_actor - one query failing costs only that query.
    """
    results: list[tuple[str, str, list[dict]]] = []
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_QUERIES) as pool:
        futures = {
            pool.submit(_run_actor, session, actor, api_token, run_input): (role, location)
            for role, location, run_input in queries
        }
        for future in as_completed(futures):
            role, location = futures[future]
            results.append((role, location, future.result()))
    return results


class ApifyLinkedInSource(JobSource):
    """LinkedIn postings via Apify's hosted scraper - no login required."""

    name = "apify_linkedin"

    def __init__(
        self,
        api_token: str,
        roles: list[str],
        locations: list[str],
        limit_per_query: int = 25,
        session: requests.Session | None = None,
    ) -> None:
        super().__init__(session)
        self.api_token = api_token
        self.roles = roles
        self.locations = locations
        self.limit_per_query = limit_per_query

    def fetch(self) -> list[JobPosting]:
        if not self.api_token:
            logger.info("%s: no Apify API token configured, skipping", self.name)
            return []

        queries = [
            (
                role, location,
                {
                    "keywords": role,
                    "location": location,
                    "limitPerSource": self.limit_per_query,
                    "scrapeCompany": False,
                    "datePosted": "pastWeek",
                },
            )
            for role in self.roles
            for location in self.locations
        ]

        postings: list[JobPosting] = []
        for role, location, items in _run_queries(self.session, LINKEDIN_ACTOR, self.api_token, queries):
            for item in items:
                external_id = str(
                    item.get("id") or item.get("trackingId") or item.get("link") or ""
                )
                url = item.get("link") or item.get("applyUrl") or ""
                if not external_id or not url:
                    continue
                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=external_id,
                        title=item.get("title", ""),
                        company=item.get("companyName", ""),
                        url=url,
                        location=item.get("location", ""),
                        description=strip_html(
                            item.get("descriptionHtml") or item.get("descriptionText", "")
                        ),
                        salary_range=item.get("salary") or "",
                    )
                )
            logger.info(
                "%s: %r in %r -> %d postings", self.name, role, location, len(items)
            )
        return postings


class ApifyNaukriSource(JobSource):
    """Naukri postings via Apify's hosted scraper - no login required."""

    name = "apify_naukri"

    def __init__(
        self,
        api_token: str,
        roles: list[str],
        locations: list[str],
        limit_per_query: int = 25,
        session: requests.Session | None = None,
    ) -> None:
        super().__init__(session)
        self.api_token = api_token
        self.roles = roles
        self.locations = locations
        self.limit_per_query = limit_per_query

    def fetch(self) -> list[JobPosting]:
        if not self.api_token:
            logger.info("%s: no Apify API token configured, skipping", self.name)
            return []

        queries = [
            (
                role, location,
                {
                    "keywords": role,
                    "location": location,
                    "limit": self.limit_per_query,
                    "jobAge": "7",
                },
            )
            for role in self.roles
            for location in self.locations
        ]

        postings: list[JobPosting] = []
        for role, location, items in _run_queries(self.session, NAUKRI_ACTOR, self.api_token, queries):
            for item in items:
                external_id = str(item.get("id") or item.get("url") or "")
                url = item.get("url") or ""
                if not external_id or not url:
                    continue
                company = (item.get("company") or {}).get("name", "")
                description = (item.get("description") or {}).get("full", "") or (
                    item.get("description") or {}
                ).get("short", "")
                salary = (item.get("salary") or {}).get("label", "")
                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=external_id,
                        title=item.get("title", ""),
                        company=company,
                        url=url,
                        location=item.get("mode", "") or "",
                        description=strip_html(description),
                        salary_range=salary or "",
                    )
                )
            logger.info(
                "%s: %r in %r -> %d postings", self.name, role, location, len(items)
            )
        return postings


class ApifyGlassdoorSource(JobSource):
    """
    Glassdoor postings via Apify's hosted scraper - no login required.

    Unlike LinkedIn/Naukri, the `url` this Actor returns is a bare Glassdoor
    listing page, not an application form - Glassdoor has no public apply
    endpoint. There is no automated apply path for this source (see
    agents/apply_batch.py); postings land as `tailored` for manual follow-up,
    never `applied`. Enabled anyway at the user's explicit request on
    25 Aug 2026, accepting that cost.
    """

    name = "apify_glassdoor"

    def __init__(
        self,
        api_token: str,
        roles: list[str],
        locations: list[str],
        limit_per_query: int = 25,
        session: requests.Session | None = None,
    ) -> None:
        super().__init__(session)
        self.api_token = api_token
        self.roles = roles
        self.locations = locations
        self.limit_per_query = limit_per_query

    def fetch(self) -> list[JobPosting]:
        if not self.api_token:
            logger.info("%s: no Apify API token configured, skipping", self.name)
            return []

        queries = [
            (
                role, location,
                {
                    "keywords": role,
                    "location": location,
                    "limit": self.limit_per_query,
                    "daysOld": 7,
                },
            )
            for role in self.roles
            for location in self.locations
        ]

        postings: list[JobPosting] = []
        for role, location, items in _run_queries(self.session, GLASSDOOR_ACTOR, self.api_token, queries):
            for item in items:
                external_id = str(item.get("id") or item.get("url") or "")
                url = item.get("url") or ""
                if not external_id or not url:
                    continue
                employer = item.get("employer") or {}
                location_info = item.get("location") or {}
                pay = item.get("pay") or {}
                salary_range = ""
                if pay.get("min") or pay.get("max"):
                    salary_range = f"{pay.get('min') or ''}-{pay.get('max') or ''} {pay.get('currency') or ''}".strip()
                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=external_id,
                        title=item.get("title", ""),
                        company=employer.get("name", ""),
                        url=url,
                        location=location_info.get("name", "") or "",
                        description=strip_html(item.get("description", "")),
                        salary_range=salary_range,
                    )
                )
            logger.info(
                "%s: %r in %r -> %d postings", self.name, role, location, len(items)
            )
        return postings


class ApifyIndeedSource(JobSource):
    """
    Indeed postings via Apify's hosted scraper - no login required.

    Like Glassdoor, the stored `url` is the board's listing page rather than an
    application form, so these are for manual follow-up.
    """

    name = "apify_indeed"

    def __init__(
        self,
        api_token: str,
        roles: list[str],
        locations: list[str],
        limit_per_query: int = 25,
        session: requests.Session | None = None,
        country: str = "in",
    ) -> None:
        super().__init__(session)
        self.api_token = api_token
        self.roles = roles
        self.locations = locations
        self.limit_per_query = limit_per_query
        self.country = country

    def fetch(self) -> list[JobPosting]:
        if not self.api_token:
            logger.info("%s: no Apify API token configured, skipping", self.name)
            return []

        queries = [
            (
                role, location,
                {
                    "country": self.country,
                    "title": role,
                    "location": location,
                    "limit": self.limit_per_query,
                    "datePosted": "7",
                },
            )
            for role in self.roles
            for location in self.locations
        ]

        postings: list[JobPosting] = []
        for role, location, items in _run_queries(self.session, INDEED_ACTOR, self.api_token, queries):
            for item in items:
                external_id = str(item.get("key") or item.get("url") or "")
                url = item.get("url") or ""
                if not external_id or not url or item.get("expired"):
                    continue
                place = item.get("location") or {}
                pay = item.get("baseSalary") or {}
                salary_range = ""
                if pay.get("min") or pay.get("max"):
                    salary_range = (
                        f"{pay.get('min') or ''}-{pay.get('max') or ''} "
                        f"{pay.get('currencyCode') or ''}"
                    ).strip()
                    if pay.get("unitOfWork"):
                        salary_range += f" per {pay['unitOfWork'].lower()}"
                description = item.get("description") or {}
                postings.append(
                    JobPosting(
                        source=self.name,
                        external_id=external_id,
                        title=item.get("title", ""),
                        company=(item.get("employer") or {}).get("name", "") or "",
                        url=url,
                        location=", ".join(
                            part for part in (place.get("city"), place.get("countryName")) if part
                        ),
                        description=strip_html(
                            description.get("html") or description.get("text") or ""
                        ),
                        salary_range=salary_range,
                    )
                )
            logger.info(
                "%s: %r in %r -> %d postings", self.name, role, location, len(items)
            )
        return postings
