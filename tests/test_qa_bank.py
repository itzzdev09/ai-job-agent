"""
Tests for the free-text application-question answer bank.

Concentrates on find_similar(): a false match reuses one essay answer where
a different question was asked, which is worse than leaving the field blank
(the same risk applicant.never_answer exists to avoid for config answers).
"""

import pytest

from agents.qa_bank import _normalize, find_similar, save
from database.db import get_connection


@pytest.fixture
def qa_rows():
    """A couple of seeded answers, isolated from the real bank by cleanup."""
    ids = []
    ids.append(
        save(
            "Please share an example of how you would support a frustrated "
            "customer who is facing challenges?",
            "Acknowledge the frustration first, then explain what's actually "
            "happening and what I'm doing about it.",
            category="customer support", company="stripe",
        )
    )
    ids.append(
        save(
            "Could you share an example of a technical or complex problem "
            "you have solved for a client?",
            "Automated a manual weekly reporting process, cutting an 8-hour "
            "task down to a few minutes.",
            category="technical problem", company="stripe",
        )
    )
    yield ids
    with get_connection() as conn:
        conn.executemany("DELETE FROM qa_bank WHERE id = ?", [(i,) for i in ids])


class TestNormalize:
    def test_strips_punctuation_and_case(self):
        assert _normalize("Great WORK, truly!") == "great work truly"

    def test_collapses_whitespace(self):
        assert _normalize("a   b\tc") == "a b c"

    def test_strips_a_leading_question_stem(self):
        assert _normalize("Tell us about a time you led a project.") == "you led a project"

    def test_leaves_text_with_no_known_stem_untouched(self):
        assert _normalize("What is your expected salary?") == "what is your expected salary"


class TestSave:
    def test_duplicate_question_and_answer_is_not_re_saved(self, qa_rows):
        first_id = qa_rows[0]
        again = save(
            "Please share an example of how you would support a frustrated "
            "customer who is facing challenges?",
            "Acknowledge the frustration first, then explain what's actually "
            "happening and what I'm doing about it.",
        )
        assert again == 0
        assert first_id != 0


class TestFindSimilar:
    def test_matches_reworded_question(self, qa_rows):
        match = find_similar(
            "Tell us about a time you supported a frustrated customer."
        )
        assert match is not None
        assert "Acknowledge the frustration" in match.answer

    def test_no_match_below_threshold(self, qa_rows):
        assert find_similar("What is your expected salary?") is None

    def test_empty_question_never_matches(self, qa_rows):
        assert find_similar("") is None

    def test_picks_the_closer_of_two_candidates(self, qa_rows):
        match = find_similar(
            "Share an example of a complex technical problem you solved for a client."
        )
        assert match is not None
        assert "Automated a manual weekly reporting" in match.answer
