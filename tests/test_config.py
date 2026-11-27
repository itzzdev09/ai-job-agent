"""Sanity checks for configuration loading."""

from config.settings import load_settings


def test_load_settings_returns_expected_defaults():
    settings = load_settings()
    assert settings.paths.database.name == "job_agent.db"
    assert isinstance(settings.job_search.sources, list)
    # `linkedin` (browser) is currently off in favour of apify_linkedin;
    # `naukri` (browser) is back on since apify_naukri started 402ing.
    assert "greenhouse" in settings.job_search.sources
    assert "naukri" in settings.job_search.sources
    assert settings.browser.chrome_debug_port > 0


def test_role_families_cover_technical_support_and_hr():
    roles = load_settings().job_search.roles
    assert "analyst" in roles                # covers data/business/quality analyst
    assert "engineer" in roles               # covers software/support engineer
    assert "customer support" in roles
    assert "talent acquisition" in roles     # HR-adjacent
    assert "management trainee" in roles


def test_candidate_is_configured_as_fresher():
    settings = load_settings()
    assert settings.job_search.experience_level == "fresher"
    assert settings.job_search.max_years_required <= 2


def test_resume_page_limit_is_one():
    """The 1-page rule is a hard product requirement; guard it against config drift."""
    assert load_settings().resume.max_pages == 1


def test_daily_goals_reflect_outreach_first_strategy():
    """Outreach to HR is the primary channel; direct applications are secondary."""
    goals = load_settings().daily_goals
    assert 15 <= goals.outreach <= 50  # raised 30 -> 40 on 11 Aug 2026; bound left headroom
    assert goals.outreach > goals.applications
    assert goals.outreach <= goals.outreach_hard_ceiling
    assert goals.min_seconds_between_emails > 0
