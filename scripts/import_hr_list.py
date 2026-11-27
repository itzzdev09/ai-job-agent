"""
Import the compiled HR directory into `contacts`.

Provenance is recorded honestly. These addresses were not published by the
companies for this purpose - they come from third-party directories of unknown
age - so they enter at a confidence below anything the recruiter agent finds
itself, and well below the `auto_send.min_confidence` gate. Nothing here can
ever go out unattended, which is the correct default for a list whose first
five sends produced two bounces.

Rows the extraction already flagged as damaged (a truncated domain) are
skipped rather than imported and retired later: they were never addresses.

Run with: python -m scripts.import_hr_list
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from config.logger import get_logger
from config.settings import get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Below outreach.auto_send.min_confidence (0.85) on purpose: a compiled list is
# a lead, not a published hiring address.
COMPILED_CONFIDENCE = 0.35
SOURCE = "compiled_list"


def import_workbook(path: Path, dry_run: bool = False) -> dict[str, int]:
    from openpyxl import load_workbook

    sheet = load_workbook(path, data_only=True)["HR Contacts"]
    counts = {"imported": 0, "skipped_flagged": 0, "already_present": 0, "no_email": 0}

    init_db()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with get_connection() as conn:
        for row in sheet.iter_rows(min_row=2, values_only=True):
            name, email, company, title = (row[0], row[1], row[2], row[3])
            check = str(row[6] or "") if len(row) > 6 else ""

            if not email or "@" not in str(email):
                counts["no_email"] += 1
                continue
            if "BAD DOMAIN" in check:
                counts["skipped_flagged"] += 1
                continue

            email = str(email).strip().lower()
            company = str(company or "").strip() or email.split("@", 1)[1]

            existing = conn.execute(
                "SELECT id FROM contacts WHERE LOWER(email) = ?", (email,)
            ).fetchone()
            if existing:
                counts["already_present"] += 1
                continue

            if dry_run:
                counts["imported"] += 1
                continue

            conn.execute(
                """
                INSERT INTO contacts
                    (company, name, title, channel, email, source, source_url,
                     confidence, verified, discovered_at)
                VALUES (?, ?, ?, 'email', ?, ?, '', ?, 1, ?)
                """,
                (
                    company[:80], (str(name).strip() if name else None),
                    (str(title).strip()[:80] if title else None),
                    email, SOURCE, COMPILED_CONFIDENCE, now,
                ),
            )
            counts["imported"] += 1

    return counts


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Import the compiled HR list into contacts.")
    parser.add_argument(
        "--path", type=Path,
        default=settings.paths.output / "hr_contacts_master.xlsx",
        help="Workbook to import.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Count without writing.")
    args = parser.parse_args()

    if not args.path.exists():
        raise SystemExit(f"No workbook at {args.path}")

    counts = import_workbook(args.path, dry_run=args.dry_run)
    print(
        f"\nimported {counts['imported']}, already present {counts['already_present']}, "
        f"skipped (bad domain) {counts['skipped_flagged']}, no email {counts['no_email']}"
    )
    print(f"\nAll imported at confidence {COMPILED_CONFIDENCE} - below the auto-send "
          f"threshold, so none of these can go out unattended.")
    print("Verify them before drafting:  python -m agents.verify_agent")


if __name__ == "__main__":
    main()
