"""
Tests for the application tracker.

The export is only half of it. The half that matters is `sync_back`: the
workbook is the one place the user records that a recruiter replied, and a
sync that drops or mangles those edits loses information the database never
had. So the tests concentrate on what comes back in - unknown statuses must be
refused rather than written, and an unchanged row must not be touched.
"""

import sqlite3

import pytest

from agents.tracker_agent import (
    COLUMNS,
    STATUSES,
    ApplicationRow,
    _questions_left,
    _short_date,
    export,
    load_outreach,
    load_rows,
    sync_back,
)
from database.db import get_connection, init_db


class TestFieldFormatting:
    def test_short_date_drops_the_time(self):
        assert _short_date("2026-08-08T09:21:40+00:00") == "2026-08-08"

    def test_short_date_tolerates_empty(self):
        assert _short_date("") == ""

    def test_questions_left_pulls_the_count(self):
        notes = "4 field(s) filled; resume attached; 5 question(s) LEFT FOR YOU"
        assert _questions_left(notes) == "5"

    def test_questions_left_blank_when_none_outstanding(self):
        assert _questions_left("7 field(s) filled; resume attached") == ""

    def test_questions_left_tolerates_empty_notes(self):
        assert _questions_left("") == ""


class TestRowShape:
    def test_cell_count_matches_the_header(self):
        """A row that is not the width of the header silently shifts columns."""
        row = ApplicationRow(
            job_id=1, company="c", role="r", source="s", location="l",
            status="tailored",
            open_questions="", discovered="2026-08-08", url="u", notes="n",
        )
        assert len(row.as_cells()) == len(COLUMNS)


@pytest.fixture
def tracker_db(tmp_path, monkeypatch):
    """A database with one application, isolated from the real one."""
    init_db()
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO jobs (id, source, external_id, title, company, url, discovered_at)"
            " VALUES (99001, 'greenhouse', 'test-99001', 'Test Role', 'testco',"
            " 'https://example.test/1', '2026-08-08T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO applications (job_id, company, role, source, status, notes)"
            " VALUES (99001, 'testco', 'Test Role', 'greenhouse', 'tailored', 'seeded')"
        )
    yield
    with get_connection() as conn:
        conn.execute("DELETE FROM applications WHERE job_id = 99001")
        conn.execute("DELETE FROM jobs WHERE id = 99001")


class TestRoundTrip:
    def _set_status(self, path, job_id, status):
        from openpyxl import load_workbook

        workbook = load_workbook(path)
        sheet = workbook["Applications"]
        for row in sheet.iter_rows(min_row=2):
            if row[0].value == job_id:
                row[5].value = status
                break
        workbook.save(path)

    def _status_of(self, job_id):
        with get_connection() as conn:
            row = conn.execute(
                "SELECT status FROM applications WHERE job_id = ?", (job_id,)
            ).fetchone()
        return row["status"] if row else None

    def test_export_then_sync_applies_the_edit(self, tracker_db, tmp_path):
        path = tmp_path / "tracker.xlsx"
        export(path)
        self._set_status(path, 99001, "interview")

        result = sync_back(path)

        assert result["changed"] >= 1
        assert self._status_of(99001) == "interview"

    def test_unknown_status_is_refused_not_written(self, tracker_db, tmp_path):
        path = tmp_path / "tracker.xlsx"
        export(path)
        self._set_status(path, 99001, "intervew")  # typo

        result = sync_back(path)

        assert result["ignored"] >= 1
        assert self._status_of(99001) == "tailored"

    def test_unchanged_row_is_left_alone(self, tracker_db, tmp_path):
        path = tmp_path / "tracker.xlsx"
        export(path)

        result = sync_back(path)

        assert result["changed"] == 0
        assert self._status_of(99001) == "tailored"

    def test_applied_gets_a_timestamp(self, tracker_db, tmp_path):
        """'applied' with no date ages from nothing and never shows as stale."""
        path = tmp_path / "tracker.xlsx"
        export(path)
        self._set_status(path, 99001, "applied")

        sync_back(path)

        with get_connection() as conn:
            row = conn.execute(
                "SELECT applied_at FROM applications WHERE job_id = 99001"
            ).fetchone()
        assert row["applied_at"]

    def test_missing_workbook_is_a_clear_error(self, tmp_path):
        with pytest.raises(SystemExit, match="No tracker at"):
            sync_back(tmp_path / "nope.xlsx")

    def test_stale_discovered_cell_never_overwrites_a_real_status(self, tracker_db, tmp_path):
        """
        'discovered' is the export default for a job with no application row,
        never a status the user chose. A sheet exported while a job was still
        just discovered must not, on re-sync, revert the 'applied'/'tailored'
        the pipeline set afterwards.
        """
        path = tmp_path / "tracker.xlsx"
        export(path)
        self._set_status(path, 99001, "discovered")  # sheet is now stale

        result = sync_back(path)

        assert result["changed"] == 0
        assert self._status_of(99001) == "tailored"

    def test_stale_sheet_never_reverts_applied_to_tailored(self, tracker_db, tmp_path):
        """
        Same staleness problem one stage later: a sheet exported while a job
        was 'tailored', synced back *after* an apply run moved it to
        'applied' in between, must not undo that apply. Live fallout on 12
        Sep 2026: exactly this sequence flipped 451 real applications back to
        'tailored' and erased them from the count.
        """
        path = tmp_path / "tracker.xlsx"
        export(path)  # sheet now says 'tailored' for 99001

        with get_connection() as conn:
            conn.execute(
                "UPDATE applications SET status = 'applied', applied_at = '2026-09-12T00:00:00+00:00'"
                " WHERE job_id = 99001"
            )

        result = sync_back(path)  # sheet still says 'tailored' - stale

        assert result["changed"] == 0
        assert self._status_of(99001) == "applied"

    def test_rejected_is_always_writable_regardless_of_rank(self, tracker_db, tmp_path):
        """A rejection is a real outcome at any stage, not a pipeline rank - it
        must go through even though 'rejected' ranks below 'applied'."""
        path = tmp_path / "tracker.xlsx"
        export(path)
        with get_connection() as conn:
            conn.execute("UPDATE applications SET status = 'applied' WHERE job_id = 99001")
        self._set_status(path, 99001, "rejected")

        result = sync_back(path)

        assert result["changed"] == 1
        assert self._status_of(99001) == "rejected"


class TestExportShape:
    def test_every_status_has_a_row_on_the_pipeline_sheet(self, tracker_db, tmp_path):
        from openpyxl import load_workbook

        path = tmp_path / "tracker.xlsx"
        export(path)
        sheet = load_workbook(path)["Pipeline"]
        listed = [sheet.cell(row=index, column=1).value for index in range(2, len(STATUSES) + 2)]
        assert listed == list(STATUSES)

    def test_status_column_is_validated(self, tracker_db, tmp_path):
        """Without the dropdown, a typo'd status drops the row out of every count."""
        from openpyxl import load_workbook

        path = tmp_path / "tracker.xlsx"
        export(path)
        sheet = load_workbook(path)["Applications"]
        assert sheet.data_validations.dataValidation, "Status column has no dropdown"


class TestOutreachSheetExcludesVerification:
    """
    The Outreach sheet must show real outreach only. The user asked (11 Aug
    2026) that the secondary account's deliverability pings never be counted
    alongside real numbers - blending `kind='verification'` rows into this
    sheet would do exactly that silently.
    """

    def _contact(self, conn, email: str) -> int:
        return conn.execute(
            """
            INSERT INTO contacts (company, channel, email, source, source_url,
                                  confidence, verified, discovered_at)
            VALUES ('Acme', 'email', ?, 'compiled_list', '', 0.35, 1,
                    '2026-08-08T00:00:00+00:00')
            """,
            (email,),
        ).lastrowid

    def test_a_verification_ping_never_appears(self):
        init_db()
        with get_connection() as conn:
            contact_id = self._contact(conn, "ping-only@acme.com")
            conn.execute(
                """
                INSERT INTO outreach (contact_id, company, channel, subject, body,
                                      status, drafted_at, sender, kind)
                VALUES (?, 'Acme', 'email', 'Quick check', 'hi', 'sent',
                        '2026-08-12T00:00:00+00:00', 'secondary', 'verification')
                """,
                (contact_id,),
            )
            rows = load_outreach(conn)

        assert not any(row[1] == "ping-only@acme.com" for row in rows)

    def test_a_real_outreach_message_does_appear_with_its_sender(self):
        init_db()
        with get_connection() as conn:
            contact_id = self._contact(conn, "real@acme.com")
            conn.execute(
                """
                INSERT INTO outreach (contact_id, company, channel, subject, body,
                                      status, drafted_at, sender, kind)
                VALUES (?, 'Acme', 'email', 'Hello', 'hi', 'sent',
                        '2026-08-12T00:00:00+00:00', 'primary', 'outreach')
                """,
                (contact_id,),
            )
            rows = load_outreach(conn)

        match = next(row for row in rows if row[1] == "real@acme.com")
        assert match[5] == "primary"  # Sender column


class TestRefresh:
    """
    `refresh` runs after an application. It must sync before it exports, or a
    Status the user typed is silently replaced by the database's stale value.
    """

    def test_refresh_preserves_a_user_status_edit(self, tracker_db, tmp_path):
        from openpyxl import load_workbook

        from agents.tracker_agent import export, refresh

        path = tmp_path / "tracker.xlsx"
        export(path)

        workbook = load_workbook(path)
        sheet = workbook["Applications"]
        for row in sheet.iter_rows(min_row=2):
            if row[0].value == 99001:
                row[5].value = "interview"
                break
        workbook.save(path)

        refresh(path)

        sheet = load_workbook(path)["Applications"]
        statuses = {
            row[0].value: row[5].value
            for row in sheet.iter_rows(min_row=2)
            if isinstance(row[0].value, int)
        }
        assert statuses[99001] == "interview", "refresh clobbered the user's edit"

    def test_refresh_swallows_failures(self, tracker_db, tmp_path, monkeypatch):
        """A tracker problem must never fail an application that already went out."""
        import agents.tracker_agent as tracker

        def boom(*args, **kwargs):
            raise OSError("disk on fire")

        monkeypatch.setattr(tracker, "export", boom)
        assert tracker.refresh(tmp_path / "tracker.xlsx") is None
