"""
A growing bank of free-text application-question answers, written once by a
human and reused from then on.

Deliberately separate from config.yaml's applicant.answers: those are short
factual/yes-no fields the user commits and reviews in a text editor. These
are narrative essay answers ("tell us about a time you...") - exactly the
kind of question applicant.never_answer keeps out of config-driven auto-fill
("written in your voice or not at all"). A match from here is always
surfaced to apply_agent as a *suggestion*, never something that silently
marks a form ready_to_submit - see FillReport.suggested in apply_agent.py.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher

from config.logger import get_logger
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Below this, two questions are treated as unrelated - reusing an answer to a
# loosely-similar question is worse than leaving the field blank, the same
# principle applicant.answer_for() follows for config-driven answers.
SIMILARITY_THRESHOLD = 0.6

# The same behavioral question gets asked with wildly different boilerplate
# company to company ("tell us about a time you..." vs "share an example of
# how you would..."), which drags down whole-string similarity even though
# the actual question is identical - confirmed empirically: "tell us about a
# time you supported a frustrated customer" only scores 0.53 against the
# near-identical "please share an example of how you would support a
# frustrated customer..." with no stem stripped, below any threshold that
# still rejects genuinely different questions. Stripping the stem first
# compares only the part that varies by question, not by phrasing style.
# Longest phrases first, so a longer stem always wins over a shorter prefix
# of itself.
_QUESTION_STEMS = (
    "please share an example of how you would ",
    "share an example of how you would ",
    "could you share an example of ",
    "can you share an example of ",
    "please share an example of ",
    "share an example of ",
    "tell us about a time ",
    "tell me about a time ",
    "walk us through a time ",
    "describe an example of ",
    "describe a time ",
    "could you describe ",
    "can you describe ",
    "give an example of ",
    "provide an example of ",
)


def _normalize(text: str) -> str:
    """Lowercase, strip punctuation noise, and drop a leading question-stem phrase."""
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for stem in _QUESTION_STEMS:
        if cleaned.startswith(stem):
            return cleaned[len(stem):]
    return cleaned


@dataclass(frozen=True)
class QAMatch:
    question: str
    answer: str
    similarity: float
    company: str
    role: str


def save(
    question: str,
    answer: str,
    category: str = "",
    company: str = "",
    role: str = "",
    job_id: int | None = None,
    source: str = "manual",
) -> int:
    """Store a question/answer pair. Returns the new row id, or 0 if it was already there."""
    init_db()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO qa_bank
                (question, answer, category, company, role, job_id, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                question.strip(), answer.strip(), category or None, company or None,
                role or None, job_id, source,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        return cursor.lastrowid if cursor.rowcount else 0


def find_similar(question: str, threshold: float = SIMILARITY_THRESHOLD) -> QAMatch | None:
    """
    The best-matching stored answer for `question`, or None if nothing clears `threshold`.

    Matched on normalized text similarity rather than the substring rule
    applicant.answer_for() uses for config answers - these questions vary in
    wording company to company ("tell us about a time..." vs "share an
    example of...") in a way a fixed substring can't catch, but the
    underlying question is the same.
    """
    init_db()
    target = _normalize(question)
    if not target:
        return None

    with get_connection() as conn:
        rows = conn.execute(
            "SELECT question, answer, company, role FROM qa_bank ORDER BY created_at DESC"
        ).fetchall()

    best: QAMatch | None = None
    for row in rows:
        score = SequenceMatcher(None, target, _normalize(row["question"])).ratio()
        if score >= threshold and (best is None or score > best.similarity):
            best = QAMatch(
                question=row["question"], answer=row["answer"], similarity=round(score, 3),
                company=row["company"] or "", role=row["role"] or "",
            )
    return best


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Log a manually-answered application question so future forms can reuse it.",
    )
    parser.add_argument("--question", required=True, help="The question exactly as the form asked it.")
    parser.add_argument("--answer", required=True, help="Your answer, in your own words.")
    parser.add_argument("--category", default="", help="Freeform tag, e.g. 'customer support'.")
    parser.add_argument("--company", default="")
    parser.add_argument("--role", default="")
    parser.add_argument("--job-id", type=int, default=None)
    args = parser.parse_args()

    row_id = save(
        args.question, args.answer, category=args.category,
        company=args.company, role=args.role, job_id=args.job_id,
    )
    if row_id:
        print(f"Saved as qa_bank row {row_id}.")
    else:
        print("Already had this exact question/answer pair - nothing new to save.")


if __name__ == "__main__":
    main()
