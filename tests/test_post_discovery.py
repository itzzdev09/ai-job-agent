"""
Tests for LinkedIn hiring-post discovery: queries, post ids, de-duplication.

The browser is faked. What matters here is that the same post seen through
three overlapping searches becomes one opening, and that a post keeps a stable
id across runs so it isn't ingested twice tomorrow.
"""

import pytest

from agents.post_discovery import build_queries, post_id, read_posts
from config.settings import get_settings


class FakePage:
    def __init__(self, items, blocked: bool = False):
        self.items = items
        self.blocked = blocked
        self.visited: list[str] = []

    def goto(self, url, **_kwargs):
        self.visited.append(url)

    def content(self):
        return "Please verify you are a human" if self.blocked else "<html>results</html>"

    def evaluate(self, _script):
        return self.items

    def mouse_wheel(self, *_args):
        pass


@pytest.fixture(autouse=True)
def no_navigation_delay(monkeypatch):
    """Neutralize navigation, pacing and scrolling so tests don't sleep."""
    monkeypatch.setattr("browser.page_session.goto", lambda page, url, **kw: True)
    monkeypatch.setattr("browser.page_session.scroll_to_load", lambda *a, **kw: None)


# ---------- queries ----------

def test_queries_are_phrased_the_way_posts_are_written():
    """'hiring data analyst Hyderabad' finds the post; 'Data Analyst II' doesn't."""
    queries = build_queries(get_settings())
    assert any(query.startswith("hiring ") for query in queries)
    assert any("Hyderabad" in query for query in queries)


def test_remote_gets_its_own_phrasing():
    queries = build_queries(get_settings())
    assert any(query.endswith("remote") for query in queries)


def test_queries_cover_every_configured_role_and_location():
    browser_search = get_settings().job_search.browser_search
    expected = len(browser_search.roles) * len(browser_search.locations)
    assert len(build_queries(get_settings())) == expected


# ---------- post identity ----------

def test_a_urn_is_used_as_the_id_when_present():
    assert post_id({"urn": "urn:li:activity:123", "url": "", "text": "x"}) == "urn:li:activity:123"


def test_an_activity_id_is_recovered_from_the_url():
    item = {"urn": "", "url": "https://www.linkedin.com/feed/update/urn:li:activity:987", "text": "x"}
    assert post_id(item) == "urn:li:activity:987"


def test_the_id_falls_back_to_the_text_and_stays_stable():
    item = {"urn": "", "url": "", "text": "We're hiring a data analyst"}
    assert post_id(item) == post_id(dict(item))


def test_different_posts_get_different_ids():
    first = post_id({"urn": "", "url": "", "text": "We're hiring an analyst"})
    second = post_id({"urn": "", "url": "", "text": "We're hiring an engineer"})
    assert first != second


# ---------- reading ----------

def test_reads_posts_with_their_author_and_link():
    page = FakePage([{
        "text": "We're hiring a Junior Data Analyst in Hyderabad. Mail cv@zylo.in " + "x" * 60,
        "urn": "urn:li:activity:1",
        "url": "https://www.linkedin.com/posts/arjun_hiring-activity-1",
        "author": "Arjun Rao",
        "authorProfile": "https://www.linkedin.com/in/arjunrao",
    }])

    posts = read_posts(page, "hiring data analyst Hyderabad")

    assert len(posts) == 1
    assert posts[0].posted_by == "Arjun Rao"
    assert posts[0].external_id == "urn:li:activity:1"
    assert posts[0].emails == ["cv@zylo.in"]      # scanned on the way in
    assert posts[0].source == "linkedin_post"


def test_a_checkpoint_stops_reading_rather_than_being_worked_around():
    page = FakePage([{"text": "x" * 100, "urn": "1", "url": "", "author": "", "authorProfile": ""}],
                    blocked=True)
    assert read_posts(page, "hiring data analyst") == []


def test_an_unreadable_page_returns_nothing_instead_of_raising():
    class BrokenPage(FakePage):
        def evaluate(self, _script):
            raise RuntimeError("selector drift")

    assert read_posts(BrokenPage([]), "hiring analyst") == []


def test_posts_are_scanned_for_phone_numbers_too():
    page = FakePage([{
        "text": "Hiring analysts! WhatsApp +91 98765 43210 or mail hr@acme.in. " + "x" * 60,
        "urn": "urn:li:activity:2", "url": "", "author": "", "authorProfile": "",
    }])
    posts = read_posts(page, "hiring analyst")
    assert posts[0].phones == ["9876543210"]
    assert posts[0].emails == ["hr@acme.in"]


class TestStructuralExtraction:
    """
    LinkedIn's content search ships build-hashed class names ("_5d460f9c")
    that change every deploy. Every class-based selector this module used to
    rely on returned zero posts while the page rendered normally, so the
    extractor must anchor on structure instead.
    """

    def test_extractor_does_not_depend_on_linkedin_class_names(self):
        from agents.post_discovery import EXTRACT_JS

        for dead_selector in (
            "feed-shared-update-v2",
            "update-components-actor__title",
            "update-components-text",
        ):
            assert dead_selector not in EXTRACT_JS, (
                f"{dead_selector} is a build-hashed LinkedIn class; it will "
                "silently match nothing after their next deploy"
            )

    def test_extractor_anchors_on_the_accessibility_heading(self):
        """'Feed post' is a screen-reader label; removing it breaks their a11y."""
        from agents.post_discovery import EXTRACT_JS

        assert "feed post" in EXTRACT_JS.lower()
        assert "role=\"heading\"" in EXTRACT_JS or "role=\\\"heading\\\"" in EXTRACT_JS
