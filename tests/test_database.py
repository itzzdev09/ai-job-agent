"""Sanity checks for the SQLite schema and connection helpers."""

from database.db import get_connection, init_db


def test_init_db_creates_tables():
    init_db()
    with get_connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert "jobs" in tables
    assert "applications" in tables


def test_insert_job_and_application_roundtrip():
    init_db()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO jobs (source, external_id, title, company, url, discovered_at)
            VALUES ('test_source', 'test_1', 'Software Engineer', 'Acme', 'https://example.com', '2026-08-07T00:00:00')
            """
        )
        job_id = conn.execute(
            "SELECT id FROM jobs WHERE source = 'test_source' AND external_id = 'test_1'"
        ).fetchone()["id"]

        conn.execute(
            """
            INSERT INTO applications (job_id, company, role, source, status)
            VALUES (?, 'Acme', 'Software Engineer', 'test_source', 'discovered')
            """,
            (job_id,),
        )

    with get_connection() as conn:
        row = conn.execute(
            "SELECT status FROM applications WHERE job_id = ?", (job_id,)
        ).fetchone()
    assert row["status"] == "discovered"


def test_duplicate_application_is_rejected():
    import sqlite3

    init_db()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO jobs (source, external_id, title, company, url, discovered_at)
            VALUES ('test_source', 'test_2', 'Backend Engineer', 'Beta', 'https://example.com/2', '2026-08-07T00:00:00')
            """
        )
        job_id = conn.execute(
            "SELECT id FROM jobs WHERE source = 'test_source' AND external_id = 'test_2'"
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO applications (job_id, company, role, source) VALUES (?, 'Beta', 'Backend Engineer', 'test_source')",
            (job_id,),
        )

    try:
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO applications (job_id, company, role, source) VALUES (?, 'Beta', 'Backend Engineer', 'test_source')",
                (job_id,),
            )
        raised = False
    except sqlite3.IntegrityError:
        raised = True

    assert raised, "Inserting a second application for the same job_id should violate UNIQUE(job_id)"
