"""
Tests for job discovery: filtering, seniority exclusion, ranking, de-dup, storage.

These use constructed postings rather than live HTTP so the suite stays fast
and deterministic. Connector parsing is exercised separately against recorded
API response shapes.
"""

import pytest

import html as html_module

from agents.job_sources.base import JobPosting, strip_html
from agents.search_agent import (
    deduplicate,
    exceeds_experience_ceiling,
    is_too_senior,
    location_rank,
    matches_role,
    required_years,
    score_posting,
    store,
)
from config.settings import get_settings
from database.db import get_connection


def make_posting(**overrides) -> JobPosting:
    defaults = dict(
        source="greenhouse",
        external_id="1",
        title="Data Analyst",
        company="Acme",
        url="https://example.com/1",
        location="Bangalore",
        description="Python and SQL required.",
    )
    defaults.update(overrides)
    return JobPosting(**defaults)


# ---------- role matching ----------

@pytest.mark.parametrize(
    "title,expected",
    [
        ("Data Analyst", True),
        ("Senior Data Scientist", True),
        ("Software Developer II", True),
        ("Customer Support Specialist", True),
        ("Associate Product Manager", True),
        ("Registered Nurse", False),
        ("Warehouse Picker", False),
    ],
)
def test_matches_role(title, expected):
    roles = get_settings().job_search.roles
    assert matches_role(title, roles) is expected


# ---------- seniority filtering ----------

@pytest.mark.parametrize(
    "title,expected",
    [
        ("Senior Data Analyst", True),
        ("Staff Software Engineer", True),
        ("Engineering Manager", True),
        ("Director of Analytics", True),
        ("Principal Data Scientist", True),
        ("Data Analyst", False),
        ("Software Developer", False),
        ("Associate Data Engineer", False),
        ("Management Trainee", False),
        ("MIS Executive", False),
    ],
)
def test_is_too_senior_for_fresher(title, expected):
    assert is_too_senior(title, "fresher") is expected


def test_senior_level_excludes_nothing_junior():
    assert is_too_senior("Senior Data Analyst", "senior") is False


# ---------- scoring ----------

def test_role_match_scores_higher_than_no_match():
    settings = get_settings()
    matched = score_posting(make_posting(title="Data Analyst"), settings)
    unmatched = score_posting(make_posting(title="Landscape Architect"), settings)
    assert matched > unmatched


def test_skill_overlap_raises_score():
    settings = get_settings()
    rich = make_posting(
        description="python sql machine learning pandas pytorch scikit-learn power bi"
    )
    sparse = make_posting(description="No relevant technologies mentioned.")
    assert score_posting(rich, settings) > score_posting(sparse, settings)


def test_score_stays_within_bounds():
    settings = get_settings()
    posting = make_posting(
        title="Data Analyst",
        description="python sql machine learning pandas pytorch scikit-learn power bi postgresql data analysis etl",
        remote_type="remote",
    )
    score = score_posting(posting, settings)
    assert 0.0 <= score <= 1.0


# ---------- de-duplication ----------

def test_same_role_across_boards_collapses_to_one():
    postings = [
        make_posting(source="greenhouse", external_id="1", title="Data Analyst", relevance_score=0.6),
        make_posting(source="lever", external_id="2", title="data  analyst", relevance_score=0.8),
    ]
    unique = deduplicate(postings)
    assert len(unique) == 1
    assert unique[0].relevance_score == 0.8  # keeps the better-scored copy


def test_different_companies_are_not_deduplicated():
    postings = [
        make_posting(company="Acme", external_id="1"),
        make_posting(company="Globex", external_id="2"),
    ]
    assert len(deduplicate(postings)) == 2


# ---------- storage ----------

def test_store_inserts_and_ignores_duplicates():
    postings = [make_posting(external_id="job-1"), make_posting(external_id="job-2")]
    assert store(postings) == 2
    assert store(postings) == 0  # same source+external_id, already known

    with get_connection() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
    assert count == 2


# ---------- html handling ----------

def test_strip_html_produces_readable_text():
    raw = "<p>Build <strong>pipelines</strong>.</p><ul><li>Python</li><li>SQL</li></ul>"
    text = strip_html(raw)
    assert "<" not in text
    assert "Build pipelines." in text
    assert "Python" in text


def test_strip_html_unescapes_entities():
    assert strip_html("<p>R&amp;D &gt; 50%</p>") == "R&D > 50%"


def test_strip_html_handles_escaped_markup():
    """
    Greenhouse serves descriptions escaped, so the markup only becomes real
    markup after unescaping - if that happens last, every tag survives.
    """
    escaped = html_module.escape("<p>Build <strong>pipelines</strong> with Python.</p>")
    text = strip_html(escaped)

    assert "<p>" not in text and "<strong>" not in text
    assert "Build pipelines with Python." in text


def test_a_real_greenhouse_description_comes_through_clean():
    raw = (
        "&lt;p&gt;&lt;strong&gt;About Stripe&lt;/strong&gt;&lt;/p&gt;"
        "&lt;p&gt;&lt;span style=\"font-weight: 400;\"&gt;We need 2 years of "
        "experience with SQL.&lt;/span&gt;&lt;/p&gt;"
    )
    text = strip_html(raw)

    assert "<" not in text
    assert "style=" not in text
    assert "About Stripe" in text
    assert "2 years of experience with SQL." in text


def test_years_parsing_is_not_defeated_by_markup():
    """The HTML bug reached the experience filter: tags broke the sentence split."""
    from agents.search_agent import required_years

    raw = "&lt;li&gt;Minimum 5 years of experience required&lt;/li&gt;"
    assert required_years(strip_html(raw)) == 5


# ---------- fresher experience filtering ----------

@pytest.mark.parametrize(
    "description,expected",
    [
        ("We need 5+ years of experience in Python.", 5),
        ("Minimum 3 years experience required.", 3),
        ("2-5 years of relevant experience.", 2),  # floor, not ceiling
        ("Fresh graduates welcome to apply.", 0),
        ("", 0),
        ("Our company was founded 12 years ago.", 0),  # no 'experience' in sentence
    ],
)
def test_required_years_extraction(description, expected):
    assert required_years(description) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        # Naukri slug: the band is always here even when the description omits it.
        ("https://www.naukri.com/job-listings-data-analyst-acme-bengaluru-5-to-7-years-270826926871", 5),
        ("https://www.naukri.com/job-listings-mis-executive-acme-bengaluru-0-to-2-years-230626505589", 0),
        ("https://www.naukri.com/job-listings-sr-analyst-acme-hyderabad-8-to-13-years-070826502717", 8),
        ("https://boards.greenhouse.io/acme/jobs/123", 0),  # non-Naukri: nothing to parse
    ],
)
def test_required_years_reads_the_naukri_url_band(url, expected):
    assert required_years("", "", url) == expected


def test_naukri_url_band_filters_a_role_whose_text_hides_the_requirement():
    """A 5-7yr Naukri role with no years in its description must still be caught."""
    settings = get_settings()
    posting = make_posting(
        description="Work with SQL and Power BI on reporting dashboards.",
        url="https://www.naukri.com/job-listings-data-analyst-acme-bengaluru-5-to-7-years-99",
    )
    assert exceeds_experience_ceiling(posting, settings) is True


def test_fresher_ceiling_rejects_senior_requirements():
    settings = get_settings()
    demanding = make_posting(description="You will need 6+ years of experience.")
    accessible = make_posting(description="Fresh graduates encouraged. No experience required.")
    assert exceeds_experience_ceiling(demanding, settings) is True
    assert exceeds_experience_ceiling(accessible, settings) is False


def test_two_years_is_still_worth_applying_for_a_fresher():
    """max_years_required=2 means a '2 years' ask stays in the funnel."""
    settings = get_settings()
    posting = make_posting(description="Looking for 2 years of experience.")
    assert exceeds_experience_ceiling(posting, settings) is False


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Business Intelligence Engineer (2-4 years)", 2),
        ("Firmware Engineer(5-7 years)", 5),
        ("Data Analyst", 0),
        ("Support Engineer 2", 0),  # a level number is not a year requirement
    ],
)
def test_years_requirement_in_title_is_detected(title, expected):
    """India-style postings often put the ask in the title, with no 'experience' word."""
    assert required_years("", title) == expected


def test_title_years_requirement_filters_the_posting():
    settings = get_settings()
    posting = make_posting(title="Firmware Engineer(5-7 years)", description="Great team.")
    assert exceeds_experience_ceiling(posting, settings) is True


# ---------- location preference ----------

@pytest.mark.parametrize(
    "location,canonical",
    [
        ("Hyderabad, India", "Hyderabad"),
        ("Secunderabad", "Hyderabad"),
        ("Telangana", "Hyderabad"),
        ("HITEC City, Hyderabad", "Hyderabad"),
        ("Bengaluru, Karnataka", "Bangalore"),
        ("Greater Noida", "Noida"),
        ("New Delhi", "Delhi"),
        ("Gurugram", "Gurgaon"),
        ("Calcutta", "Kolkata"),
    ],
)
def test_location_aliases_resolve_to_the_right_city(location, canonical):
    """Aliases must map to the same rank as the canonical city name."""
    preferences = get_settings().job_search.locations
    assert location_rank(location, preferences) == location_rank(canonical, preferences)


def test_unpreferred_location_has_no_rank():
    preferences = get_settings().job_search.locations
    assert location_rank("San Francisco", preferences) is None


def test_preference_order_is_strictly_descending():
    """
    Asserts relative order rather than absolute indices, so reordering
    cities in config.yaml doesn't break the suite.
    """
    preferences = get_settings().job_search.locations
    ranks = [location_rank(city, preferences) for city in preferences]
    assert ranks == sorted(ranks)
    assert ranks[0] == 0  # first entry is top preference


def test_earlier_locations_outrank_later_ones():
    settings = get_settings()
    first, last = (settings.job_search.locations[i] for i in (0, -2))
    top = score_posting(make_posting(location=first), settings)
    low = score_posting(make_posting(location=last), settings)
    nowhere = score_posting(make_posting(location="Berlin"), settings)
    assert top > low > nowhere

