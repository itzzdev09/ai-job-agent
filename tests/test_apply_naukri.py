"""
Tests for the Naukri apply path.

Naukri's apply control submits on the first click, so the tests that matter
most here are the refusals: an expired or already-applied listing must never be
treated as actionable, a recruiter questionnaire must stop the agent, and
`auto_submit: false` must mean the button is never touched at all.
"""

import dataclasses

import pytest

from agents.apply_agent import detect_ats
from agents.apply_naukri import (
    NaukriJobState,
    ROUTE_ALREADY_APPLIED,
    ROUTE_COMPANY_SITE,
    ROUTE_EASY_APPLY,
    ROUTE_EXPIRED,
    ROUTE_UNKNOWN,
    classify_route,
    find_blockers,
    is_naukri_url,
    local_master_resume,
    needs_questionnaire,
    parse_profile_resume,
    upload_profile_resume,
)
from config.settings import get_settings


class TestUrlRecognition:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.naukri.com/job-listings-data-analyst-hyderabad-280725012345",
            "https://naukri.com/job-listings-qa-engineer-bangalore-99887766",
        ],
    )
    def test_recognises_naukri_listings(self, url):
        assert is_naukri_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://boards.greenhouse.io/highradius/jobs/123",
            "https://jobs.lever.co/zeta/abc",
            "https://notnaukri.com/jobs/1",
        ],
    )
    def test_rejects_other_boards(self, url):
        assert not is_naukri_url(url)

    def test_apply_agent_routes_naukri_separately(self):
        """detect_ats must not fall through to 'unknown' for Naukri."""
        assert detect_ats("https://www.naukri.com/job-listings-x-123456") == "naukri"


class TestRouteClassification:
    def test_easy_apply_when_apply_offered(self):
        assert classify_route("Apply\nSave\nJob description") == ROUTE_EASY_APPLY

    def test_company_site_route(self):
        assert classify_route("Apply on company site") == ROUTE_COMPANY_SITE

    def test_already_applied_wins_over_apply_control(self):
        """A stale Apply button often survives in the DOM; text must win."""
        text = "You have already applied to this job\nApply"
        assert classify_route(text) == ROUTE_ALREADY_APPLIED

    def test_expired_wins_over_apply_control(self):
        text = "This job is no longer available\nApply"
        assert classify_route(text) == ROUTE_EXPIRED

    def test_unknown_when_nothing_recognisable(self):
        assert classify_route("Loading...") == ROUTE_UNKNOWN


class TestBlockers:
    def test_login_wall_is_a_blocker(self):
        assert "login" in find_blockers("Login to apply for this job")

    def test_bot_check_is_a_blocker(self):
        assert "bot check" in find_blockers("Please verify you are a human")

    def test_clean_page_has_no_blockers(self):
        assert find_blockers("Apply\nJob description\nSave") == []


class TestQuestionnaire:
    def test_detects_recruiter_questions(self):
        assert needs_questionnaire("The recruiter wants to know a few more details")

    def test_plain_listing_has_none(self):
        assert not needs_questionnaire("Apply\nJob description")


class TestProfileResume:
    def test_reads_naukris_current_date_format(self):
        """Naukri renders 'Uploaded on Nov 19, 2025'."""
        resume = parse_profile_resume(
            "Resume\nAlex Sample Resume-1.pdf\nUploaded on Nov 19, 2025",
            filename="Alex Sample Resume-1.pdf",
        )
        assert resume.filename == "Alex Sample Resume-1.pdf"
        assert resume.uploaded_on == "Nov 19, 2025"
        assert resume.known

    def test_reads_legacy_date_format(self):
        resume = parse_profile_resume(
            "Uploaded on 07 Aug 2026", filename="r.pdf"
        )
        assert resume.uploaded_on == "07 Aug 2026"

    def test_unknown_when_nothing_attached(self):
        assert not parse_profile_resume("", filename="").known


class TestActionability:
    def test_easy_apply_without_blockers_is_actionable(self):
        assert NaukriJobState(url="u", route=ROUTE_EASY_APPLY).actionable

    @pytest.mark.parametrize(
        "route", [ROUTE_ALREADY_APPLIED, ROUTE_EXPIRED, ROUTE_COMPANY_SITE, ROUTE_UNKNOWN]
    )
    def test_other_routes_are_never_actionable(self, route):
        assert not NaukriJobState(url="u", route=route).actionable

    def test_blockers_make_it_unactionable(self):
        state = NaukriJobState(url="u", route=ROUTE_EASY_APPLY, blockers=["bot check"])
        assert not state.actionable

    def test_summary_reports_blockers(self):
        state = NaukriJobState(url="u", route=ROUTE_EASY_APPLY, blockers=["login"])
        assert "BLOCKED: login" in state.summary()


class TestLocalMasterResume:
    """Which PDF gets re-uploaded to the profile - never a job-tailored one."""

    def _settings(self, tmp_path, naukri_profile_resume=None):
        base = get_settings()
        resumes_dir = tmp_path / "resumes"
        resumes_dir.mkdir()
        paths = dataclasses.replace(
            base.paths,
            resume_source=resumes_dir / "main.tex",
            naukri_profile_resume=naukri_profile_resume,
        )
        applicant = dataclasses.replace(base.applicant, full_name="Alex Sample")
        return dataclasses.replace(base, paths=paths, applicant=applicant), resumes_dir

    def test_prefers_explicit_config_path(self, tmp_path):
        explicit = tmp_path / "chosen.pdf"
        explicit.write_bytes(b"%PDF-1.4")
        settings, _ = self._settings(tmp_path, naukri_profile_resume=explicit)
        assert local_master_resume(settings) == explicit

    def test_configured_path_missing_returns_none_rather_than_guessing(self, tmp_path):
        missing = tmp_path / "gone.pdf"
        settings, resumes_dir = self._settings(tmp_path, naukri_profile_resume=missing)
        (resumes_dir / "Alex_Sample_Resume.pdf").write_bytes(b"%PDF-1.4")
        assert local_master_resume(settings) is None

    def test_picks_name_matched_pdf_over_tailored_variant(self, tmp_path):
        settings, resumes_dir = self._settings(tmp_path)
        (resumes_dir / "Alex_Sample_Resume_Microsoft.pdf").write_bytes(b"%PDF-1.4")
        master = resumes_dir / "Alex_Sample_Resume.pdf"
        master.write_bytes(b"%PDF-1.4")
        assert local_master_resume(settings) == master

    def test_falls_back_to_newest_pdf_when_no_name_match(self, tmp_path):
        settings, resumes_dir = self._settings(tmp_path)
        only = resumes_dir / "SomeOtherName.pdf"
        only.write_bytes(b"%PDF-1.4")
        assert local_master_resume(settings) == only

    def test_no_pdfs_in_resumes_dir_returns_none(self, tmp_path):
        settings, _ = self._settings(tmp_path)
        assert local_master_resume(settings) is None


class _FakeUploadElement:
    def __init__(self):
        self.files = None
        self.should_fail = False

    def set_input_files(self, path):
        if self.should_fail:
            raise RuntimeError("boom")
        self.files = path


class _FakeUploadPage:
    """Matches exactly one selector, so tests can prove the fallback chain works."""

    def __init__(self, matching_selector: str | None):
        self.matching_selector = matching_selector
        self.element = _FakeUploadElement() if matching_selector else None
        self.waited_ms = 0

    def query_selector(self, selector):
        return self.element if selector == self.matching_selector else None

    def wait_for_timeout(self, ms):
        self.waited_ms += ms


class TestUploadProfileResume:
    def test_uploads_via_generic_fallback_selector(self, tmp_path):
        """Only the last, most-generic candidate in RESUME_UPLOAD_INPUT_SELECTORS matches."""
        page = _FakeUploadPage(matching_selector="input[type='file']")
        pdf = tmp_path / "r.pdf"
        pdf.write_bytes(b"%PDF-1.4")

        assert upload_profile_resume(page, pdf) is True
        assert page.element.files == str(pdf)
        assert page.waited_ms > 0

    def test_no_upload_control_found_returns_false(self, tmp_path):
        page = _FakeUploadPage(matching_selector=None)
        assert upload_profile_resume(page, tmp_path / "r.pdf") is False

    def test_set_input_files_failure_returns_false_not_raise(self, tmp_path):
        page = _FakeUploadPage(matching_selector="input[type='file']")
        page.element.should_fail = True
        assert upload_profile_resume(page, tmp_path / "r.pdf") is False
