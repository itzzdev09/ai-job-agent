"""
Tests for hiring-post parsing.

The posts here are written in the style they actually appear in - emoji,
hashtags, broken lines, Indian phone formats - because that is what the
extraction has to survive. No model calls: the deterministic layer and the
verification layer are both testable without one, and they are the layers that
decide whether a resume goes to the right address.
"""

import pytest

from agents.post_parser import (
    HiringPost,
    ParsedPost,
    extract_emails,
    extract_links,
    extract_phones,
    looks_like_opening,
    scan,
    store_post,
    verify_against_post,
)
from database.db import get_connection, init_db

REAL_POST = """
🚀 We're hiring! Zylo Analytics is looking for a Junior Data Analyst to join our
Hyderabad team.

What we want:
- 0-2 years experience (freshers welcome!)
- Strong SQL and Python
- Comfort with Power BI

Send your CV to careers@zyloanalytics.in or DM me directly.
Applications close Friday.

#hiring #dataanalyst #hyderabad #freshers
"""

# The shape that broke verification in practice: requirements written as prose,
# which the model faithfully condenses into annotated skill names.
ANNOTATED_POST = """
🚀 WE ARE HIRING 🚀
Zylo Analytics is expanding our Hyderabad team - looking for a Junior Data Analyst!

What we're looking for:
✅ 0-2 years of experience (freshers with strong projects welcome!)
✅ Solid SQL — you should be comfortable writing joins and window functions
✅ Python for data work (pandas)
✅ Any BI tool — we use Power BI

📩 Mail your CV to arjun@zyloanalytics.in
#hiring #dataanalyst #hyderabad
"""

JOB_SEEKER_POST = """
After 3 wonderful years, my last working day at Acme was Friday. I'm now
#OpenToWork and looking for opportunities as a Data Analyst in Hyderabad.
Any leads would be appreciated! Reach me at myname@gmail.com
#opentowork #dataanalyst
"""

COURSE_SPAM_POST = """
🔥 100% PLACEMENT GUARANTEE 🔥
Our new Data Science batch starting Monday! Limited seats available.
Course fee: ₹45,000. Enroll now — mail admissions@learnfast.co.in
#datascience #placement
"""

ENGAGEMENT_BAIT_POST = """
I have 15 referrals available at top MNCs!
Comment "interested" and I'll DM you the details. Like and share to help others!
"""


# ---------- deterministic extraction ----------

def test_extracts_the_published_address():
    assert extract_emails(REAL_POST) == ["careers@zyloanalytics.in"]


def test_extracts_several_addresses_in_order():
    text = "Mail hr@acme.com or careers@acme.com"
    assert extract_emails(text) == ["hr@acme.com", "careers@acme.com"]


def test_deduplicates_and_lowercases_addresses():
    text = "Mail HR@Acme.com or hr@acme.com"
    assert extract_emails(text) == ["hr@acme.com"]


def test_strips_trailing_punctuation_from_an_address():
    assert extract_emails("Write to careers@acme.com.") == ["careers@acme.com"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Call +91 98765 43210", ["9876543210"]),
        ("WhatsApp 9876543210", ["9876543210"]),
        ("Reach me on +919876543210", ["9876543210"]),
        ("Call 98765-43210", ["9876543210"]),
        ("No number here", []),
    ],
)
def test_extracts_indian_mobile_numbers(text, expected):
    assert extract_phones(text) == expected


def test_extracts_application_links():
    text = "Apply at https://acme.com/careers or https://forms.gle/abc123"
    assert extract_links(text) == ["https://acme.com/careers", "https://forms.gle/abc123"]


# ---------- the pre-filter ----------

def test_a_real_opening_passes_the_prefilter():
    assert looks_like_opening(REAL_POST) is True


@pytest.mark.parametrize(
    "post,label",
    [
        (JOB_SEEKER_POST, "someone looking for work"),
        (COURSE_SPAM_POST, "course selling"),
        (ENGAGEMENT_BAIT_POST, "engagement bait"),
    ],
)
def test_the_prefilter_rejects_lookalikes(post, label):
    assert looks_like_opening(post) is False, f"should reject {label}"


def test_a_job_seeker_post_using_hiring_words_is_still_rejected():
    """'Companies are hiring, I'm open to work' is a candidate post."""
    text = "Lots of companies hiring for data roles right now. I'm open to work!"
    assert looks_like_opening(text) is False


def test_the_prefilter_survives_emoji_and_broken_lines():
    text = "🚀 We're\n  hiring!!  Junior\nAnalyst — mail cv to a@b.com"
    assert looks_like_opening(text) is True


# ---------- verification against the post ----------

def make_parsed(**overrides) -> ParsedPost:
    defaults = dict(
        is_opening=True, company="Zylo Analytics", role="Junior Data Analyst",
        location="Hyderabad", experience_required="0-2 years",
        skills=["SQL", "Python", "Power BI"], apply_instructions="Send your CV",
        reason="Real opening.",
    )
    defaults.update(overrides)
    return ParsedPost(**defaults)


def test_a_faithful_reading_passes_verification():
    assert verify_against_post(make_parsed(), REAL_POST) == []


def test_an_invented_company_is_caught():
    problems = verify_against_post(make_parsed(company="Globex Corp"), REAL_POST)
    assert any("company" in problem for problem in problems)


def test_an_invented_role_is_caught():
    problems = verify_against_post(make_parsed(role="Senior ML Engineer"), REAL_POST)
    assert any("role" in problem for problem in problems)


def test_invented_skills_are_caught():
    """The model must not add skills the post never named."""
    problems = verify_against_post(
        make_parsed(skills=["SQL", "Kubernetes", "Scala"]), REAL_POST
    )
    assert any("Kubernetes" in problem for problem in problems)
    assert any("Scala" in problem for problem in problems)


@pytest.mark.parametrize(
    "skill",
    [
        "SQL (joins, window functions)",   # the exact string that was rejected
        "Python (pandas)",
        "Power BI / BI tools",
        "strong SQL",
    ],
)
def test_a_faithfully_annotated_skill_is_not_a_fabrication(skill):
    """
    The post says "Solid SQL - you should be comfortable writing joins and window
    functions". Reading that as "SQL (joins, window functions)" is correct, and
    demanding a verbatim match rejected it - silently discarding a real opening.
    """
    parsed = make_parsed(company="Zylo Analytics", role="Junior Data Analyst", skills=[skill])
    assert verify_against_post(parsed, ANNOTATED_POST) == []


@pytest.mark.parametrize(
    "skill",
    ["SQL and Kubernetes", "Python (django)", "Power BI / Tableau"],
)
def test_annotation_does_not_smuggle_in_an_invented_skill(skill):
    """Every significant word must still come from the post."""
    parsed = make_parsed(company="Zylo Analytics", role="Junior Data Analyst", skills=[skill])
    assert verify_against_post(parsed, ANNOTATED_POST) != []


def test_a_role_is_still_matched_strictly():
    """Titles are quoted from the post, so word-scatter must not pass."""
    problems = verify_against_post(make_parsed(role="Data Junior Team Analyst"), REAL_POST)
    assert any("role" in problem for problem in problems)


def test_verification_tolerates_punctuation_and_case_differences():
    assert verify_against_post(make_parsed(company="zylo analytics"), REAL_POST) == []


# ---------- actionability ----------

def test_a_post_with_an_address_is_actionable():
    post = scan(REAL_POST)
    post.parsed = make_parsed()
    assert post.contact_email == "careers@zyloanalytics.in"
    assert post.is_actionable is True


def test_a_post_with_no_way_to_respond_is_not_actionable():
    post = scan("We're hiring a Data Analyst in Hyderabad. Great team!")
    post.parsed = make_parsed()
    assert post.is_actionable is False


def test_a_post_that_is_not_an_opening_is_never_actionable():
    post = scan(REAL_POST)
    post.parsed = make_parsed(is_opening=False)
    assert post.is_actionable is False


def test_a_post_reachable_only_by_link_is_still_actionable():
    post = scan("We're hiring! Apply at https://acme.com/jobs", url="https://linkedin.com/p/1")
    post.parsed = make_parsed()
    assert post.is_actionable is True


# ---------- storage ----------

def test_storing_a_post_creates_a_job_and_a_contact():
    post = scan(REAL_POST, source="linkedin_post", external_id="urn:li:activity:1",
                posted_by="Arjun Rao", url="https://linkedin.com/posts/1")
    post.parsed = make_parsed()

    job_id = store_post(post)
    assert job_id is not None

    with get_connection() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        contact = conn.execute(
            "SELECT * FROM contacts WHERE job_id = ?", (job_id,)
        ).fetchone()

    assert job["kind"] == "social_post"
    assert job["company"] == "Zylo Analytics"
    assert job["contact_email"] == "careers@zyloanalytics.in"
    assert job["post_text"].strip().startswith("🚀")

    assert contact["email"] == "careers@zyloanalytics.in"
    assert contact["source"] == "social_post"
    assert contact["verified"] == 1


def test_a_published_address_outranks_every_other_contact_source():
    """The poster wrote it down asking to be mailed - nothing beats that."""
    from agents.recruiter_agent import SOURCE_CONFIDENCE

    post = scan(REAL_POST, external_id="urn:li:activity:2")
    post.parsed = make_parsed()
    job_id = store_post(post)

    with get_connection() as conn:
        confidence = conn.execute(
            "SELECT confidence FROM contacts WHERE job_id = ?", (job_id,)
        ).fetchone()["confidence"]

    assert confidence > SOURCE_CONFIDENCE["job_description"]


def test_the_same_post_is_not_stored_twice():
    post = scan(REAL_POST, external_id="urn:li:activity:3")
    post.parsed = make_parsed()

    first = store_post(post)
    second = store_post(post)
    assert first == second

    with get_connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE external_id = 'urn:li:activity:3'"
        ).fetchone()["n"]
    assert count == 1


def test_a_non_actionable_post_is_not_stored():
    post = scan(JOB_SEEKER_POST)
    post.parsed = make_parsed(is_opening=False)
    assert store_post(post) is None

    init_db()
    with get_connection() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
    assert count == 0


def test_a_post_without_a_company_falls_back_to_the_poster():
    post = scan("We're hiring a Data Analyst! Mail cv@startup.in",
                external_id="urn:li:activity:4", posted_by="Arjun Rao")
    post.parsed = make_parsed(company="", role="Data Analyst", skills=[])
    job_id = store_post(post)

    with get_connection() as conn:
        company = conn.execute(
            "SELECT company FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()["company"]
    assert company == "Arjun Rao"
