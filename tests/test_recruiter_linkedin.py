"""
Tests for LinkedIn-assisted recruiter discovery.

The browser is never started: search-result cards are fed in as the raw text
lines Playwright would return. What's actually being tested is the judgment -
who counts as hiring staff, and that nothing is stored without approval.
"""

import pytest

from agents.recruiter_linkedin import (
    RecruiterCandidate,
    clean_profile_lines,
    parse_candidate,
    review,
    search_query,
    store_confirmed,
)
from agents.recruiter_agent import load_contacts


def make_candidate(**overrides) -> RecruiterCandidate:
    defaults = dict(
        name="Priya Nair",
        headline="Talent Acquisition Specialist at Acme",
        profile_url="https://www.linkedin.com/in/priya-nair",
        company="Acme",
    )
    defaults.update(overrides)
    return RecruiterCandidate(**defaults)


# ---------- who counts as hiring staff ----------

@pytest.mark.parametrize(
    "headline,expected",
    [
        ("Talent Acquisition Specialist at Acme", True),
        ("Senior Technical Recruiter", True),
        ("HR Business Partner", True),
        ("People Operations Lead", True),
        ("Campus Hiring - Acme", True),
        ("Software Engineer at Acme", False),
        ("Product Manager", False),
    ],
)
def test_identifies_hiring_staff(headline, expected):
    assert make_candidate(headline=headline).looks_like_hiring_staff is expected


@pytest.mark.parametrize(
    "headline",
    [
        "Aspiring HR Professional | Open to work",
        "Fresher seeking Talent Acquisition roles",
        "Ex-Recruiter, now looking for opportunities",
    ],
)
def test_excludes_candidates_who_merely_mention_hiring(headline):
    """Someone job-hunting in HR is not someone who can hire you."""
    assert make_candidate(headline=headline).looks_like_hiring_staff is False


# ---------- card parsing ----------

def test_clean_profile_lines_drops_linkedin_chrome():
    lines = ["Priya Nair", "Priya Nair", "· 2nd", "Status is offline",
             "Talent Acquisition at Acme", "Connect", "Message"]
    assert clean_profile_lines(lines) == ["Priya Nair", "Talent Acquisition at Acme"]


def test_parses_a_search_result_card():
    lines = ["Priya Nair", "· 2nd", "Talent Acquisition Specialist at Acme", "Hyderabad, India"]
    candidate = parse_candidate(lines, "https://www.linkedin.com/in/priya-nair", "Acme")
    assert candidate.name == "Priya Nair"
    assert candidate.headline == "Talent Acquisition Specialist at Acme"
    assert candidate.looks_like_hiring_staff is True


def test_rejects_a_card_whose_first_line_is_not_a_name():
    lines = ["Senior Technical Recruiter hiring across data and platform teams now"]
    assert parse_candidate(lines, "https://www.linkedin.com/in/x", "Acme") is None


def test_rejects_an_empty_card():
    assert parse_candidate([], "https://www.linkedin.com/in/x", "Acme") is None


def test_search_query_targets_hiring_roles_at_the_company():
    query = search_query("Acme")
    assert "Acme" in query
    assert "recruiter" in query.lower()


# ---------- storage and the approval gate ----------

def test_store_confirmed_saves_a_linkedin_contact():
    assert store_confirmed(make_candidate()) is True

    stored = load_contacts("Acme")
    assert len(stored) == 1
    assert stored[0].channel == "linkedin"
    assert stored[0].email == ""            # no address, and none was invented
    assert stored[0].profile_url == "https://www.linkedin.com/in/priya-nair"
    assert stored[0].name == "Priya Nair"
    assert stored[0].handle == "https://www.linkedin.com/in/priya-nair"


def test_storing_the_same_profile_twice_does_not_duplicate():
    store_confirmed(make_candidate())
    store_confirmed(make_candidate(headline="Senior Talent Partner at Acme"))
    stored = load_contacts("Acme")
    assert len(stored) == 1
    assert stored[0].title == "Senior Talent Partner at Acme"  # refreshed in place


def test_linkedin_and_email_contacts_coexist_for_one_company():
    """The two partial-unique indexes must not collide across channels."""
    from agents.recruiter_agent import Contact, store

    store([Contact(company="Acme", email="careers@acme.com",
                   source="company_site", confidence=0.85)])
    store_confirmed(make_candidate())

    stored = load_contacts("Acme")
    assert {c.channel for c in stored} == {"email", "linkedin"}


def test_review_stores_nothing_when_the_user_declines(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    assert review([make_candidate()]) == 0
    assert load_contacts("Acme") == []


def test_review_stores_only_what_is_approved(monkeypatch):
    answers = iter(["y", "n"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))

    candidates = [
        make_candidate(name="Priya Nair", profile_url="https://www.linkedin.com/in/priya"),
        make_candidate(name="Ravi Kumar", profile_url="https://www.linkedin.com/in/ravi"),
    ]
    assert review(candidates) == 1

    stored = load_contacts("Acme")
    assert [c.name for c in stored] == ["Priya Nair"]


def test_a_non_interactive_run_declines_rather_than_storing(monkeypatch):
    """No stdin must never mean 'yes' for something that contacts a person."""
    def raise_eof(*_):
        raise EOFError

    monkeypatch.setattr("builtins.input", raise_eof)
    assert review([make_candidate()]) == 0


def test_likely_recruiters_are_offered_before_other_profiles(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    review([
        make_candidate(name="Dev Engineer", headline="Software Engineer at Acme",
                       profile_url="https://www.linkedin.com/in/dev"),
        make_candidate(name="Priya Nair", headline="Technical Recruiter at Acme",
                       profile_url="https://www.linkedin.com/in/priya"),
    ])
    output = capsys.readouterr().out
    assert output.index("Priya Nair") < output.index("Dev Engineer")
