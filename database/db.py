"""
SQLite connection and schema management for the application tracker.

All agents should go through get_connection() / init_db() here rather than
opening sqlite3 connections directly, so the schema and file location stay
defined in exactly one place.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from config.settings import get_settings

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def init_db() -> None:
    """Create the database file and tables if they don't already exist. Safe to call every run."""
    settings = get_settings()
    settings.paths.database.parent.mkdir(parents=True, exist_ok=True)

    with get_connection() as conn:
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())
        migrate_contacts(conn)
        migrate_contact_hygiene(conn)
        migrate_draft_attempts(conn)
        migrate_outreach_sender(conn)
        migrate_outreach_kind(conn)
        migrate_outreach_replied(conn)
        migrate_jobs(conn)


# Columns added to `jobs` after the first release, in the order they must be
# applied. Additive-only, so ALTER TABLE is enough here - unlike the contacts
# migration, nothing needs a table rebuild.
JOB_COLUMNS_ADDED = (
    ("kind", "TEXT NOT NULL DEFAULT 'board'"),
    ("post_text", "TEXT"),
    ("posted_by", "TEXT"),
    ("posted_by_profile", "TEXT"),
    ("contact_email", "TEXT"),
    ("apply_instructions", "TEXT"),
)


def migrate_jobs(conn: sqlite3.Connection) -> list[str]:
    """
    Add social-post columns to a `jobs` table created before they existed.

    Returns the columns added, so a caller can log an upgrade rather than it
    happening invisibly.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    if not existing:
        return []

    added: list[str] = []
    for name, definition in JOB_COLUMNS_ADDED:
        if name not in existing:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            added.append(name)
    return added


def migrate_contacts(conn: sqlite3.Connection) -> bool:
    """
    Bring a `contacts` table created by an earlier version up to the current shape.

    `CREATE TABLE IF NOT EXISTS` silently does nothing when the table already
    exists, so a database from before LinkedIn contacts still has `email NOT
    NULL` and no `channel` column. Dropping NOT NULL is not something SQLite's
    ALTER TABLE can do, so the table is rebuilt and copied - the standard
    SQLite migration dance. Returns True if a migration ran.
    """
    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(contacts)")}
    if not columns or "channel" in columns:
        return False  # fresh database, or already migrated

    conn.executescript(
        """
        ALTER TABLE contacts RENAME TO contacts_old;

        CREATE TABLE contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company TEXT NOT NULL,
            name TEXT,
            title TEXT,
            channel TEXT NOT NULL DEFAULT 'email',
            email TEXT,
            profile_url TEXT,
            source TEXT NOT NULL,
            source_url TEXT,
            confidence REAL NOT NULL,
            verified INTEGER NOT NULL DEFAULT 0,
            job_id INTEGER REFERENCES jobs (id),
            discovered_at TEXT NOT NULL,
            UNIQUE (company, email),
            UNIQUE (company, profile_url)
        );

        INSERT INTO contacts (
            id, company, name, title, channel, email, profile_url,
            source, source_url, confidence, verified, job_id, discovered_at
        )
        SELECT id, company, name, title, 'email', email, NULL,
               source, source_url, confidence, verified, job_id, discovered_at
        FROM contacts_old;

        DROP TABLE contacts_old;
        CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts (company);
        """
    )
    return True


# Deliverability columns added to `contacts` after the first release. Additive,
# so ALTER TABLE is enough - no rebuild, and an existing row keeps every value
# it had. A null in any of these reads as "never checked", which is the truth
# for every contact that predates the migration.
CONTACT_HYGIENE_COLUMNS = (
    ("mailbox_status", "TEXT"),
    ("checked_at", "TEXT"),
    ("retired_reason", "TEXT"),
    ("risk_score", "REAL"),
)


def migrate_contact_hygiene(conn: sqlite3.Connection) -> list[str]:
    """
    Add the deliverability columns to a `contacts` table created without them.

    Returns the columns added, so an upgrade can be logged rather than
    happening invisibly.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(contacts)")}
    if not existing:
        return []

    added: list[str] = []
    for name, definition in CONTACT_HYGIENE_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE contacts ADD COLUMN {name} {definition}")
            added.append(name)

    # Here rather than in schema.sql: that script runs in full before any
    # migration, so on an older database the column would not exist yet.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contacts_mailbox_status "
        "ON contacts (mailbox_status)"
    )
    return added


def migrate_draft_attempts(conn: sqlite3.Connection) -> bool:
    """
    Add `contacts.draft_failed_at` to a database created before this existed.

    Before this column existed, a contact whose draft failed LLM validation
    (e.g. thin company-site content that produces a generic-sounding email)
    left no trace anywhere - `draft_all` logged a warning and moved on without
    storing a row, since nothing gets stored until a draft actually passes.
    That made a failed contact indistinguishable from a never-attempted one,
    so every fresh run re-selected the same suitability-ranked failures from
    the top of the list and re-paid the same LLM call and rejection, often
    exhausting the whole `--draft-limit` before reaching any new candidate.

    A null here reads as "never attempted", true for every contact that
    predates this migration.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(contacts)")}
    if not existing or "draft_failed_at" in existing:
        return False

    conn.execute("ALTER TABLE contacts ADD COLUMN draft_failed_at TEXT")
    return True


def migrate_outreach_sender(conn: sqlite3.Connection) -> bool:
    """
    Add `outreach.sender` to a database created before dual-account routing.

    Backfilled to 'primary' by the column default, which is simply the truth:
    every row that already exists was sent (or drafted) before a secondary
    account existed, so there is nothing to infer - they were all primary.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(outreach)")}
    if not existing or "sender" in existing:
        return False

    conn.execute("ALTER TABLE outreach ADD COLUMN sender TEXT NOT NULL DEFAULT 'primary'")
    # Here rather than in schema.sql, for the same reason as
    # idx_contacts_mailbox_status: the column doesn't exist on an older
    # database until this migration runs.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outreach_sender ON outreach (sender)")
    return True


def migrate_outreach_kind(conn: sqlite3.Connection) -> bool:
    """
    Add `outreach.kind` to a database created before verification pings existed.

    Backfilled to 'outreach', which is the truth for every row written before
    this distinction existed - there was no other kind of row to write.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(outreach)")}
    if not existing or "kind" in existing:
        return False

    conn.execute("ALTER TABLE outreach ADD COLUMN kind TEXT NOT NULL DEFAULT 'outreach'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outreach_kind ON outreach (kind)")
    return True


def migrate_outreach_replied(conn: sqlite3.Connection) -> bool:
    """Add `outreach.replied_at`. Null reads as "no reply seen"."""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(outreach)")}
    if not existing or "replied_at" in existing:
        return False

    conn.execute("ALTER TABLE outreach ADD COLUMN replied_at TEXT")
    return True


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """
    Context-managed SQLite connection with foreign keys enabled and dict-like row access.

    `timeout=30` and WAL journaling both exist for the same reason: the
    database lives under `C:\\...\\OneDrive\\...`, and OneDrive's sync client
    periodically opens the file for its own purposes, holding a Windows
    byte-range lock that can outlast sqlite3's 5-second default busy timeout -
    observed directly during a 45-application batch run, where the very first
    write failed with "database is locked" even though nothing else in this
    project was touching the file. WAL also keeps a batch's many short writes
    from serializing behind whatever OneDrive is doing to the main DB file, so
    the two changes compound rather than duplicate each other.
    """
    settings = get_settings()
    conn = sqlite3.connect(settings.paths.database, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
