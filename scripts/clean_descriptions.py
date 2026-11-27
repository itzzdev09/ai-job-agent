"""
Re-clean job descriptions stored before the strip_html fix.

Greenhouse serves descriptions HTML-escaped. The original strip_html unescaped
*after* stripping tags, so the markup only became real markup once the stripping
pass had already run, and every description landed in the database as HTML soup.
That degraded everything reading it: years-of-experience parsing, skill scoring,
and the job context pasted into outreach prompts.

Re-running discovery does not fix the stored rows - `INSERT OR IGNORE` skips
jobs it has already seen - so this repairs them in place. Safe to run repeatedly:
a description with no markup is left untouched.

Run with: python -m scripts.clean_descriptions
"""

from __future__ import annotations

import argparse
import re

from agents.job_sources.base import strip_html
from config.logger import get_logger
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Enough of a tag to be markup rather than a stray angle bracket in prose.
MARKUP = re.compile(r"</?[a-zA-Z][^>]*>|&lt;/?[a-zA-Z]")


def main() -> None:
    parser = argparse.ArgumentParser(description="Strip leftover HTML from stored descriptions.")
    parser.add_argument("--dry-run", action="store_true", help="Report without writing.")
    args = parser.parse_args()

    init_db()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, description FROM jobs WHERE description IS NOT NULL AND description != ''"
        ).fetchall()

        dirty = [row for row in rows if MARKUP.search(row["description"])]
        logger.info("%d of %d descriptions contain markup", len(dirty), len(rows))

        if args.dry_run:
            for row in dirty[:3]:
                logger.info("id %d would become: %s", row["id"], strip_html(row["description"])[:120])
            print(f"\n{len(dirty)} description(s) would be cleaned. Nothing written.")
            return

        saved = 0
        for row in dirty:
            cleaned = strip_html(row["description"])
            if cleaned and cleaned != row["description"]:
                conn.execute(
                    "UPDATE jobs SET description = ? WHERE id = ?", (cleaned, row["id"])
                )
                saved += len(row["description"]) - len(cleaned)

    print(f"\n{len(dirty)} description(s) cleaned, {saved:,} characters of markup removed.")


if __name__ == "__main__":
    main()
