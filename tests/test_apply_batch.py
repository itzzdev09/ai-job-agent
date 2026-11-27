"""
Tests for the ATS batch's candidate selection.

The failure this guards against was observed live on 11 Aug 2026: a batch
sorted purely by relevance score spent its entire run on two companies
(highradius, zeta) because they happened to have the most matching postings,
while every other eligible employer sat untouched. Sorting harder doesn't fix
that - the same employers win on merit every time - so the fix is a cap.
"""

from datetime import datetime, timezone

import pytest

from agents.apply_batch import eligible_ats_jobs
from database.db import get_connection, init_db


def add_job(conn, company, title, relevance_score, source="greenhouse"):
    return conn.execute(
        """
        INSERT INTO jobs (source, external_id, title, company, url,
                          relevance_score, discovered_at)
        VALUES (?, ?, ?, ?, 'https://example.com/job', ?, ?)
        """,
        (source, f"{company}-{title}-{relevance_score}", title, company,
         relevance_score, datetime.now(timezone.utc).isoformat(timespec="seconds")),
    ).lastrowid


@pytest.fixture(autouse=True)
def _settings():
    init_db()


TEAMS = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta", "Theta", "Iota", "Kappa"]


class TestPerCompanyCap:
    def test_one_prolific_employer_does_not_fill_the_whole_batch(self):
        with get_connection() as conn:
            for team in TEAMS:
                add_job(conn, "Highradius", f"Analyst - {team} team", relevance_score=0.9)
            add_job(conn, "Acme", "Data Analyst", relevance_score=0.5)
            add_job(conn, "Beta Corp", "Data Analyst", relevance_score=0.4)

            candidates = eligible_ats_jobs(limit=5, conn=conn, max_per_company=3)

        companies = [row["company"] for row in candidates]
        assert companies.count("Highradius") <= 3
        assert "Acme" in companies
        assert "Beta Corp" in companies

    def test_the_cap_still_prefers_higher_relevance_within_each_company(self):
        with get_connection() as conn:
            add_job(conn, "Highradius", "Analyst - Weak fit", relevance_score=0.2)
            add_job(conn, "Highradius", "Analyst - Strong fit", relevance_score=0.9)
            add_job(conn, "Highradius", "Analyst - Middling fit", relevance_score=0.5)
            add_job(conn, "Highradius", "Analyst - Fourth listing", relevance_score=0.4)

            candidates = eligible_ats_jobs(limit=2, conn=conn, max_per_company=2)

        titles = {row["title"] for row in candidates}
        assert titles == {"Analyst - Strong fit", "Analyst - Middling fit"}

    def test_fewer_distinct_companies_than_limit_still_fills_from_overflow(self):
        """A cap must never under-fill the batch when there's nowhere else to draw from."""
        with get_connection() as conn:
            for i, team in enumerate(TEAMS[:5]):
                add_job(conn, "Highradius", f"Analyst - {team} team", relevance_score=0.9 - i * 0.1)

            candidates = eligible_ats_jobs(limit=5, conn=conn, max_per_company=2)

        assert len(candidates) == 5

    def test_default_cap_is_reasonable(self):
        """
        Regression: the cap must exist by default, not only when explicitly
        passed. Other companies are present so the cap has somewhere else to
        draw from - without them, filling the batch from overflow is the
        correct behaviour (see test_fewer_distinct_companies_...), which
        would make this assertion fail for the right reasons.
        """
        with get_connection() as conn:
            for team in TEAMS:
                add_job(conn, "Highradius", f"Analyst - {team} team", relevance_score=0.9)
            for team in TEAMS:
                add_job(conn, "Acme", f"Analyst - {team} team", relevance_score=0.1)

            candidates = eligible_ats_jobs(limit=10, conn=conn)

        companies = [row["company"] for row in candidates]
        assert companies.count("Highradius") < 10
        assert "Acme" in companies
