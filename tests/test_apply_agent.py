"""
Tests for the apply agent: ATS detection, field mapping, blockers, submit gating.

A fake page stands in for Playwright so form-filling logic can be driven
without a browser. The tests that matter most are the ones asserting what the
agent refuses to do: submit past a CAPTCHA, submit an incomplete form, or
submit at all while auto_submit is off.
"""

import dataclasses

import pytest

from agents.apply_agent import (
    FillReport,
    detect_ats,
    field_values,
    fill_form,
    find_blockers,
    record_application,
    resume_path_for,
    split_name,
)
from config.settings import get_settings
from database.db import get_connection, init_db


class FakeElement:
    def __init__(self, selector: str):
        self.selector = selector
        self.value = None
        self.files = None

    def fill(self, value):
        self.value = value

    def set_input_files(self, path):
        self.files = path


class FakePage:
    """Matches selectors literally: a form is declared as the selectors it has."""

    def __init__(self, selectors: list[str], text: str = "Apply for this job"):
        self.elements = {selector: FakeElement(selector) for selector in selectors}
        self.text = text

    def inner_text(self, _selector):
        return self.text

    def content(self):
        return self.text

    def query_selector(self, selector):
        return self.elements.get(selector)


@pytest.fixture
def applicant():
    return dataclasses.replace(
        get_settings().applicant,
        full_name="Jordan Doe",
        email="jordan@example.com",
        phone="+91 90000 00000",
        linkedin="https://linkedin.com/in/jordan",
    )


# ---------- ATS detection ----------

@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://boards.greenhouse.io/acme/jobs/123", "greenhouse"),
        ("https://job-boards.greenhouse.io/acme/jobs/1", "greenhouse"),
        ("https://jobs.lever.co/acme/abc-123", "lever"),
        ("https://jobs.ashbyhq.com/acme/xyz", "ashby"),
        ("https://www.linkedin.com/jobs/view/123/", "linkedin"),
        ("https://acme.wd501.myworkdayjobs.com/en-US/ACME/job/x/apply", "workday"),
        ("https://careers.acme.com/apply/9", "unknown"),
    ],
)
def test_detect_ats(url, expected):
    assert detect_ats(url) == expected


def test_detect_ats_is_not_fooled_by_a_lookalike_host():
    """greenhouse.io.evil.com is not Greenhouse."""
    assert detect_ats("https://boards.greenhouse.io.evil.com/acme") == "unknown"


# ---------- blockers ----------

@pytest.mark.parametrize(
    "text,expected",
    [
        ("Please complete the reCAPTCHA below", ["captcha"]),
        ("Create an account to continue", ["account creation"]),
        ("Sign in to apply for this role", ["login"]),
        ("Apply for Data Analyst", []),
    ],
)
def test_find_blockers(text, expected):
    assert find_blockers(text) == expected


def test_a_blocked_form_is_never_filled(applicant):
    page = FakePage(["input#email", "input#phone"], text="Please verify you are human. CAPTCHA")
    report = fill_form(page, applicant, None, "https://boards.greenhouse.io/acme/jobs/1")

    assert report.blockers == ["captcha"]
    assert report.filled == {}
    assert page.elements["input#email"].value is None


def test_a_blocked_form_is_not_ready_to_submit(applicant):
    report = FillReport(url="x", ats="greenhouse", blockers=["captcha"])
    assert report.ready_to_submit is False


def test_workday_is_never_filled_even_on_the_pre_account_chooser_page(applicant):
    """
    The chooser page ("Autofill with Resume / Apply Manually / Use My Last
    Application") carries none of BLOCKER_PATTERNS' account-creation phrases -
    those only appear one click deeper, on the Create Account step this must
    never reach. Workday detection has to be host-based, not text-based, or
    this stays silently unfillable instead of an honest blocker.
    """
    page = FakePage(
        ["input#email", "input#phone"],
        text="Autofill with Resume\nApply Manually\nUse My Last Application",
    )
    report = fill_form(
        page, applicant, None,
        "https://acme.wd501.myworkdayjobs.com/en-US/ACME/job/x/apply/applyManually",
    )

    assert report.blockers == ["account creation"]
    assert report.filled == {}
    assert page.elements["input#email"].value is None


# ---------- field mapping ----------

@pytest.mark.parametrize(
    "full,expected",
    [
        ("Jordan Doe", ("Jordan", "Doe")),
        ("Ana Maria Silva", ("Ana", "Maria Silva")),
        ("Prince", ("Prince", "")),
        ("", ("", "")),
    ],
)
def test_split_name(full, expected):
    assert split_name(full) == expected


def test_blank_profile_fields_are_never_submitted_as_empty_strings(applicant):
    values = field_values(dataclasses.replace(applicant, github="", portfolio=""))
    assert "github" not in values and "portfolio" not in values
    assert values["email"] == "jordan@example.com"


def test_fills_a_single_name_field_form(applicant):
    page = FakePage(["input#name", "input#email", "input#phone"])
    report = fill_form(page, applicant, None, "https://boards.greenhouse.io/acme/jobs/1")

    assert page.elements["input#name"].value == "Jordan Doe"
    assert page.elements["input#email"].value == "jordan@example.com"
    assert "full_name" in report.filled


def test_fills_a_split_name_form_without_also_writing_the_full_name(applicant):
    """A form with first/last must not also receive a combined name."""
    page = FakePage(["input#first_name", "input#last_name", "input#email"])
    report = fill_form(page, applicant, None, "https://jobs.lever.co/acme/1")

    assert page.elements["input#first_name"].value == "Jordan"
    assert page.elements["input#last_name"].value == "Doe"
    assert "full_name" not in report.filled


def test_fields_the_form_does_not_have_are_reported_not_invented(applicant):
    page = FakePage(["input#email"])
    report = fill_form(page, applicant, None, "https://jobs.ashbyhq.com/acme/1")

    assert list(report.filled) == ["email"]
    assert "phone" in report.skipped
    assert report.submitted is False


def test_attaches_the_resume_to_the_file_input(applicant, tmp_path):
    resume = tmp_path / "resume_job_1.pdf"
    resume.write_bytes(b"%PDF-1.4 fake")
    page = FakePage(["input#email", "input[type='file']"])

    report = fill_form(page, applicant, resume, "https://boards.greenhouse.io/acme/jobs/1")

    assert report.resume_attached is True
    assert page.elements["input[type='file']"].files == str(resume)


def test_a_form_with_no_file_input_still_fills_the_rest(applicant, tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    page = FakePage(["input#email"])

    report = fill_form(page, applicant, resume, "https://careers.acme.com/apply/1")
    assert report.resume_attached is False
    assert report.filled["email"] == "jordan@example.com"
    assert report.ready_to_submit is False  # no resume means not submittable


# ---------- readiness ----------

def test_ready_to_submit_requires_email_and_resume():
    report = FillReport(url="x", ats="lever", filled={"email": "a@b.com"}, resume_attached=True)
    assert report.ready_to_submit is True


def test_not_ready_without_an_email():
    report = FillReport(url="x", ats="lever", filled={"phone": "1"}, resume_attached=True)
    assert report.ready_to_submit is False


# ---------- required config ----------

def test_missing_applicant_details_are_reported():
    applicant = dataclasses.replace(
        get_settings().applicant, full_name="", email="", phone="+91 90000 00000"
    )
    assert applicant.missing_required() == ["email", "full_name"]


def test_a_complete_profile_reports_nothing_missing(applicant):
    assert applicant.missing_required() == []


# ---------- resume lookup ----------

def test_resume_path_prefers_the_job_specific_pdf(tmp_path):
    settings = get_settings()
    scoped = dataclasses.replace(
        settings, paths=dataclasses.replace(settings.paths, downloads=tmp_path)
    )
    (tmp_path / "resume_main.pdf").write_bytes(b"%PDF")
    (tmp_path / "resume_job_7.pdf").write_bytes(b"%PDF")

    assert resume_path_for(7, scoped).name == "resume_job_7.pdf"


def test_resume_path_falls_back_to_the_master_pdf(tmp_path):
    settings = get_settings()
    scoped = dataclasses.replace(
        settings, paths=dataclasses.replace(settings.paths, downloads=tmp_path)
    )
    (tmp_path / "resume_main.pdf").write_bytes(b"%PDF")

    assert resume_path_for(7, scoped).name == "resume_main.pdf"


def test_resume_path_is_none_when_nothing_is_compiled(tmp_path):
    settings = get_settings()
    scoped = dataclasses.replace(
        settings, paths=dataclasses.replace(settings.paths, downloads=tmp_path)
    )
    assert resume_path_for(7, scoped) is None


# ---------- tracker ----------

def insert_job() -> int:
    init_db()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO jobs (source, external_id, title, company, url,
                              relevance_score, discovered_at)
            VALUES ('greenhouse', '1', 'Data Analyst', 'Acme',
                    'https://boards.greenhouse.io/acme/jobs/1', 0.9,
                    '2026-08-07T00:00:00+00:00')
            """
        )
        return cursor.lastrowid


def test_a_prepared_form_is_not_recorded_as_applied():
    """A form left open for review is not an application."""
    job_id = insert_job()
    record_application(job_id, FillReport(url="x", ats="greenhouse", submitted=False))

    with get_connection() as conn:
        row = conn.execute(
            "SELECT status, applied_at FROM applications WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "tailored"
    assert row["applied_at"] is None


def test_a_submitted_form_is_recorded_as_applied():
    job_id = insert_job()
    record_application(job_id, FillReport(url="x", ats="greenhouse", submitted=True))

    with get_connection() as conn:
        row = conn.execute(
            "SELECT status, applied_at FROM applications WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "applied"
    assert row["applied_at"] is not None


def test_recording_twice_updates_rather_than_duplicating():
    job_id = insert_job()
    record_application(job_id, FillReport(url="x", ats="greenhouse", submitted=False))
    record_application(job_id, FillReport(url="x", ats="greenhouse", submitted=True))

    with get_connection() as conn:
        rows = conn.execute(
            "SELECT status FROM applications WHERE job_id = ?", (job_id,)
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "applied"


class TestApplicationUrl:
    """
    Lever and Ashby serve a description page and keep the form deeper, so
    opening the posting URL fills nothing. Greenhouse must be left alone.
    """

    def test_lever_gets_application_suffix(self):
        from agents.apply_agent import application_url

        assert application_url("https://jobs.lever.co/meesho/abc-123") == (
            "https://jobs.lever.co/meesho/abc-123/apply"
        )

    def test_ashby_gets_application_suffix(self):
        from agents.apply_agent import application_url

        assert application_url("https://jobs.ashbyhq.com/notion/9dd5") == (
            "https://jobs.ashbyhq.com/notion/9dd5/application"
        )

    def test_greenhouse_is_unchanged(self):
        from agents.apply_agent import application_url

        url = "https://job-boards.greenhouse.io/phonepe/jobs/7834351003"
        assert application_url(url) == url

    def test_suffix_is_not_doubled(self):
        from agents.apply_agent import application_url

        url = "https://jobs.lever.co/meesho/abc-123/apply"
        assert application_url(url) == url

    def test_existing_application_path_is_respected(self):
        from agents.apply_agent import application_url

        url = "https://jobs.ashbyhq.com/notion/9dd5/application"
        assert application_url(url) == url

    def test_query_string_is_dropped_before_suffixing(self):
        from agents.apply_agent import application_url

        assert application_url("https://jobs.lever.co/meesho/abc?src=x") == (
            "https://jobs.lever.co/meesho/abc/apply"
        )


class TestAnswerBank:
    """
    Substring matching answers questions it merely shares a word with, so the
    never-answer list is the safety net. These tests pin the cases that were
    actually wrong against a live PhonePe form.
    """

    def _applicant(self):
        from config.settings import get_settings

        return get_settings().applicant

    def test_answers_plain_gender(self):
        assert self._applicant().answer_for("Gender*") == "Male"

    def test_does_not_answer_orientation_with_gender(self):
        question = (
            "Do you consider yourself a member of the lesbian, Gay, Bisexual, "
            "and/ or Transgender community?"
        )
        applicant = self._applicant()
        assert applicant.is_off_limits(question)
        assert applicant.answer_for(question) == ""

    def test_does_not_leak_disability_into_followup(self):
        applicant = self._applicant()
        assert applicant.answer_for("Disability/ Disabilities, if any") == "No"
        assert applicant.answer_for("If Yes, nature of Disability/ Disabilities") == ""

    def test_shift_commitments_answered_as_the_user_confirmed(self):
        """the user confirmed yes to shifts, WFO, WFH and relocation on 08 Aug 2026."""
        applicant = self._applicant()
        assert applicant.answer_for("Are you comfortable working in rotational shifts?*") == "Yes"
        assert applicant.answer_for(
            "Are you comfortable with 5 days working & rotational week offs ? *"
        ) == "Yes"
        assert applicant.answer_for("Are you open for 5 days WFO?*") == "Yes"

    def test_consent_is_still_never_given_by_the_agent(self):
        applicant = self._applicant()
        question = "Do you provide your consent for us to conduct your background verification (BGV)?"
        assert applicant.is_off_limits(question)
        assert applicant.answer_for(question) == ""

    def test_certifications_answered_honestly(self):
        applicant = self._applicant()
        assert applicant.answer_for("Do you have NISM Series VII certificate ?*") == "No"

    def test_unknown_question_returns_blank(self):
        assert self._applicant().answer_for("What is your favourite colour?") == ""


class TestConsoleSafe:
    """
    Form labels are site-supplied. Lever marks required fields with U+2731,
    which a Windows cp1252 console cannot encode - and the crash happened
    after filling but before recording, losing the whole attempt.
    """

    def test_passes_ascii_through(self):
        from agents.apply_agent import console_safe

        assert console_safe("Current location") == "Current location"

    def test_does_not_raise_on_non_encodable_glyph(self):
        from agents.apply_agent import console_safe

        assert console_safe("Full name \u2731") is not None

    def test_result_encodes_to_stdout(self):
        import sys

        from agents.apply_agent import console_safe

        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        console_safe("Resume \u2731 \u2014 caf\u00e9").encode(encoding)
