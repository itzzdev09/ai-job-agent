"""
Application tracker: SQLite out to a workbook, and status edits back in.

The database is the system of record, but it is not something you can scan on
a Sunday evening or sort by "who has gone quiet". This module renders it as a
spreadsheet and, crucially, reads one column back.

Why the round trip matters
--------------------------
An export-only tracker is write-only in practice: the moment a recruiter
replies, the truth lives in a spreadsheet cell the agent will overwrite on the
next run. So exactly one column - Status - is treated as yours. `--sync` reads
it back into SQLite before any later export regenerates the file, which means
the workbook can be edited freely without becoming a fork of the data.

Everything else is regenerated from the database each time and will lose manual
edits. That asymmetry is deliberate and is stated in the sheet itself, rather
than being a rule the user has to remember.
"""

from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from config.logger import get_logger
from config.settings import Settings, get_settings
from database.db import get_connection, init_db

logger = get_logger(__name__)

FONT = "Arial"

# The pipeline, in the order a job moves through it. Anything the user types
# outside this set is preserved but flagged, since a typo'd status silently
# drops a row out of every count.
STATUSES = ("discovered", "tailored", "applied", "rejected", "interview", "offer")

# How far along the pipeline each status represents. sync_back uses this to
# refuse a status change that would move a row backward - see the note there
# for why "the sheet said so" is not enough evidence to undo real progress.
# 'rejected' is left out on purpose: a rejection is a real-world outcome that
# can land at any stage and must always be writable, not a pipeline rank.
STATUS_RANK = {"discovered": 0, "tailored": 1, "applied": 2, "interview": 3, "offer": 4}

# Only this column survives a re-export. See the module docstring.
EDITABLE_COLUMN = "Status"

COLUMNS = (
    ("Job ID", 8),
    ("Company", 20),
    ("Role", 42),
    ("Source", 12),
    ("Location", 24),
    ("Status", 13),
    ("Open Questions", 14),
    ("Discovered", 13),
    ("URL", 46),
    ("Notes", 60),
)


@dataclass(frozen=True)
class ApplicationRow:
    """One tracked application, joined across jobs and applications."""

    job_id: int
    company: str
    role: str
    source: str
    location: str
    status: str
    open_questions: str
    discovered: str
    url: str
    notes: str

    def as_cells(self) -> list:
        return [
            self.job_id, self.company, self.role, self.source, self.location,
            self.status, self.open_questions,
            self.discovered, self.url, self.notes,
        ]


def _short_date(value: str) -> str:
    """ISO timestamp to a plain date, or "" - the time of day is noise here."""
    if not value:
        return ""
    return value.split("T", 1)[0]


def _questions_left(notes: str) -> str:
    """Pull the 'N question(s) LEFT FOR YOU' count out of a fill report."""
    if not notes or "LEFT FOR YOU" not in notes:
        return ""
    for part in notes.split(";"):
        if "LEFT FOR YOU" in part:
            return part.strip().split(" ", 1)[0]
    return ""


def load_rows(conn: sqlite3.Connection) -> list[ApplicationRow]:
    """Every discovered job, joined to its application if one exists.

    This is a LEFT JOIN from `jobs`, not an inner join from `applications`, so a
    job the pipeline discovered but never tailored or applied to still lands in
    the sheet - as status 'discovered', with its URL - rather than being
    invisible. The user opens every link and applies by hand where the agent
    didn't, so a discovered-but-unattempted job is a lead, not noise: it must
    show up. Once the batch tailors or submits it, its own status replaces
    'discovered' on the next export.
    """
    query = """
        SELECT j.id                            AS job_id,
               COALESCE(a.company, j.company)   AS company,
               COALESCE(a.role, j.title)        AS role,
               COALESCE(a.source, j.source)     AS source,
               COALESCE(a.status, 'discovered') AS status,
               a.applied_at,
               a.notes,
               j.location, j.url, j.discovered_at
        FROM jobs j
        LEFT JOIN applications a ON a.job_id = j.id
        ORDER BY COALESCE(a.status, 'discovered'),
                 COALESCE(a.company, j.company), j.id
    """
    rows = []
    for row in conn.execute(query):
        notes = row["notes"] or ""
        rows.append(
            ApplicationRow(
                job_id=row["job_id"],
                company=row["company"],
                role=row["role"],
                source=row["source"],
                location=row["location"] or "",
                status=row["status"],
                open_questions=_questions_left(notes),
                discovered=_short_date(row["discovered_at"] or ""),
                url=row["url"] or "",
                notes=notes,
            )
        )
    return rows


def load_outreach(conn: sqlite3.Connection) -> list[tuple]:
    """
    Every real outreach message drafted or sent, newest first.

    Deliberately excludes `kind = 'verification'`: those are the secondary
    account's deliverability pings, not outreach - they never mention the job
    search - and the user asked (11 Aug 2026) that the secondary account never
    be counted alongside real numbers. Blending them in here would silently
    inflate this sheet with messages that were never actually outreach, which
    is exactly what was asked not to happen.

    Failures are the point of this sheet. A bounced address looks identical to
    a successful send until the delivery report is read, so `status` and
    `error` are carried through verbatim rather than summarised away.
    """
    query = """
        SELECT o.company,
               COALESCE(c.email, c.profile_url, '') AS recipient,
               o.channel, o.subject,
               CASE WHEN o.replied_at IS NULL THEN o.status ELSE 'replied' END AS status,
               o.sender,
               COALESCE(o.sent_at, '') AS sent_at,
               COALESCE(o.error, '') AS error,
               c.source, c.confidence
          FROM outreach o
          JOIN contacts c ON c.id = o.contact_id
         WHERE o.kind != 'verification'
         ORDER BY o.id DESC
    """
    rows = []
    for row in conn.execute(query):
        rows.append(
            (
                row["company"], row["recipient"], row["channel"], row["subject"],
                row["status"], row["sender"], _short_date(row["sent_at"]), row["error"],
                row["source"], row["confidence"],
            )
        )
    return rows


def _write_outreach(workbook, rows: list[tuple]) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    sheet = workbook.create_sheet("Outreach")
    headers = [
        "Company", "Recipient", "Channel", "Subject", "Status", "Sender",
        "Sent On", "Failure reason", "Address source", "Confidence",
    ]
    _style_header(sheet, headers)
    for index, width in enumerate((18, 34, 9, 46, 10, 10, 12, 52, 15, 11), start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    body = Font(name=FONT, size=10)
    failed_fill = PatternFill("solid", fgColor="F8CBAD")   # a bounce needs to shout
    sent_fill = PatternFill("solid", fgColor="E2EFDA")
    replied_fill = PatternFill("solid", fgColor="BDD7EE")

    for row_index, row in enumerate(rows, start=2):
        for col_index, value in enumerate(row, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.font = body
            cell.alignment = Alignment(vertical="top", wrap_text=col_index in (4, 8))
            if col_index == 10:
                cell.number_format = "0.00"

        status = str(row[4]).lower()
        fill = {"failed": failed_fill, "sent": sent_fill, "replied": replied_fill}.get(status)
        if fill is not None:
            for col_index in range(1, len(headers) + 1):
                sheet.cell(row=row_index, column=col_index).fill = fill

    _add_filter(sheet, len(headers), len(rows))

    note = len(rows) + 3
    sheet.cell(row=note, column=1, value="Red rows bounced - that address is dead.").font = Font(
        name=FONT, size=10, italic=True
    )
    sheet.cell(
        row=note + 1, column=1,
        value="Refresh failures with:  python -m agents.inbox_agent",
    ).font = Font(name=FONT, size=10, italic=True)
    sheet.cell(
        row=note + 2, column=1,
        value="Blue rows answered. Refresh with:  python -m agents.reply_agent",
    ).font = Font(name=FONT, size=10, italic=True)


def load_contacts(conn: sqlite3.Connection) -> list[tuple]:
    """Hiring contacts, best-confidence first."""
    query = """
        SELECT company, COALESCE(name, ''), COALESCE(title, ''), channel,
               COALESCE(email, ''), source, confidence, verified
        FROM contacts
        ORDER BY confidence DESC, company
    """
    return [tuple(row) for row in conn.execute(query)]


def _style_header(sheet, headers: list[str]) -> None:
    """Bold white-on-slate header row, frozen in place."""
    from openpyxl.styles import Alignment, Font, PatternFill

    fill = PatternFill("solid", fgColor="1F3864")
    for index, title in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=index, value=title)
        cell.font = Font(name=FONT, bold=True, color="FFFFFF", size=11)
        cell.fill = fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 28
    sheet.freeze_panes = "A2"


def _add_filter(sheet, columns: int, rows: int) -> None:
    """
    Autofilter over the data block only.

    Not `sheet.dimensions`: called after the legend is written that would
    swallow the explanatory rows into the filter, and called before it - the
    common mistake - it covers the header row alone and filters nothing.
    """
    from openpyxl.utils import get_column_letter

    if rows < 1:
        return
    sheet.auto_filter.ref = f"A1:{get_column_letter(columns)}{rows + 1}"


def _write_applications(workbook, rows: list[ApplicationRow]) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    sheet = workbook.active
    sheet.title = "Applications"
    _style_header(sheet, [name for name, _ in COLUMNS])

    for width_index, (_, width) in enumerate(COLUMNS, start=1):
        sheet.column_dimensions[get_column_letter(width_index)].width = width

    body = Font(name=FONT, size=10)
    editable = PatternFill("solid", fgColor="FFF2CC")  # yellow = yours to edit

    for row_index, row in enumerate(rows, start=2):
        for col_index, value in enumerate(row.as_cells(), start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.font = body
            cell.alignment = Alignment(vertical="top", wrap_text=col_index in (3, 10))
        status_cell = sheet.cell(row=row_index, column=6)
        status_cell.fill = editable
        status_cell.font = Font(name=FONT, size=10, bold=True)

        url_cell = sheet.cell(row=row_index, column=9)
        if row.url:
            url_cell.hyperlink = row.url
            url_cell.font = Font(name=FONT, size=10, color="0563C1", underline="single")

    # A dropdown is the whole reason status edits survive: a typo'd status is
    # invisible in the sheet and silently drops the row out of every count.
    if rows:
        validation = DataValidation(
            type="list",
            formula1=f'"{",".join(STATUSES)}"',
            allow_blank=False,
            showErrorMessage=True,
            errorTitle="Not a pipeline status",
            error="Pick one of: " + ", ".join(STATUSES),
        )
        sheet.add_data_validation(validation)
        validation.add(f"F2:F{len(rows) + 1}")

    _add_filter(sheet, len(COLUMNS), len(rows))
    _write_legend(sheet, len(rows))


def _write_legend(sheet, row_count: int) -> None:
    """Say which column is yours, next to the data rather than in a README."""
    from openpyxl.styles import Font

    start = row_count + 3
    sheet.cell(row=start, column=1, value="How this sheet works").font = Font(
        name=FONT, bold=True, size=11
    )
    notes = [
        f"The shaded {EDITABLE_COLUMN} column (yellow) is yours. Edit it as things move.",
        "Run  python -m agents.tracker_agent --sync  to read those edits back into the database.",
        "Every other column is regenerated from the database on each export - edits there are lost.",
        "Open Questions counts the fields apply_agent refused to guess. Non-empty means it is not submitted.",
    ]
    for offset, text in enumerate(notes):
        sheet.cell(row=start + 1 + offset, column=1, value=text).font = Font(
            name=FONT, size=10, italic=True
        )


def _write_summary(workbook, row_count: int, settings: Settings) -> None:
    """Counts by status, as formulas so the sheet stays live when you edit it."""
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    sheet = workbook.create_sheet("Pipeline")
    _style_header(sheet, ["Status", "Count", "Share"])
    sheet.column_dimensions["A"].width = 18
    sheet.column_dimensions["B"].width = 10
    sheet.column_dimensions["C"].width = 10

    last = max(row_count + 1, 2)
    for index, status in enumerate(STATUSES, start=2):
        sheet.cell(row=index, column=1, value=status).font = Font(name=FONT, size=10)
        count = sheet.cell(
            row=index, column=2,
            value=f"=COUNTIF(Applications!$F$2:$F${last},$A{index})",
        )
        count.font = Font(name=FONT, size=10)
        share = sheet.cell(
            row=index, column=3,
            value=f"=IFERROR($B{index}/SUM($B$2:$B${len(STATUSES) + 1}),0)",
        )
        share.font = Font(name=FONT, size=10)
        share.number_format = "0.0%"

    total_row = len(STATUSES) + 2
    sheet.cell(row=total_row, column=1, value="Total").font = Font(name=FONT, bold=True, size=10)
    total = sheet.cell(row=total_row, column=2, value=f"=SUM($B$2:$B${total_row - 1})")
    total.font = Font(name=FONT, bold=True, size=10)

    goal_row = total_row + 2
    sheet.cell(row=goal_row, column=1, value="Daily application goal").font = Font(
        name=FONT, bold=True, size=10
    )
    sheet.cell(row=goal_row, column=2, value=settings.daily_goals.applications).font = Font(
        name=FONT, size=10
    )
    sheet.cell(row=goal_row + 1, column=1, value="Daily outreach goal").font = Font(
        name=FONT, bold=True, size=10
    )
    sheet.cell(row=goal_row + 1, column=2, value=settings.daily_goals.outreach).font = Font(
        name=FONT, size=10
    )
    sheet.cell(
        row=goal_row + 3, column=1,
        value=f"Generated {datetime.now().strftime('%d %b %Y %H:%M')} from database/job_agent.db",
    ).font = Font(name=FONT, size=9, italic=True)

    for column in "ABC":
        sheet.column_dimensions[get_column_letter(ord(column) - 64)].width = 22


def _write_contacts(workbook, contacts: list[tuple]) -> None:
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    sheet = workbook.create_sheet("Contacts")
    headers = ["Company", "Name", "Title", "Channel", "Email", "Source", "Confidence", "Verified"]
    _style_header(sheet, headers)
    widths = (20, 18, 22, 10, 32, 16, 11, 9)
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    for row_index, contact in enumerate(contacts, start=2):
        for col_index, value in enumerate(contact, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.font = Font(name=FONT, size=10)
            if col_index == 7:
                cell.number_format = "0.00"
            if col_index == 8:
                cell.value = "Yes" if value else "No"

    _add_filter(sheet, len(headers), len(contacts))


def export(path: Path | None = None, settings: Settings | None = None) -> Path:
    """Write the tracker workbook and return where it went."""
    from openpyxl import Workbook

    settings = settings or get_settings()
    path = path or settings.paths.output / "application_tracker.xlsx"
    path.parent.mkdir(parents=True, exist_ok=True)

    init_db()
    with get_connection() as conn:
        rows = load_rows(conn)
        outreach = load_outreach(conn)
        contacts = load_contacts(conn)

    workbook = Workbook()
    _write_applications(workbook, rows)
    _write_summary(workbook, len(rows), settings)
    _write_outreach(workbook, outreach)
    _write_contacts(workbook, contacts)
    workbook.save(path)

    logger.info(
        "Wrote %d application(s), %d outreach message(s) and %d contact(s) to %s",
        len(rows), len(outreach), len(contacts), path,
    )
    return path


def sync_back(path: Path | None = None, settings: Settings | None = None) -> dict[str, int]:
    """
    Read the Status column back into the database.

    Only recognised statuses are applied; anything else is counted and reported
    rather than written, because a typo would otherwise become the new truth
    for that job.
    """
    from openpyxl import load_workbook

    settings = settings or get_settings()
    path = path or settings.paths.output / "application_tracker.xlsx"
    if not path.exists():
        raise SystemExit(f"No tracker at {path}. Run --export first.")

    workbook = load_workbook(path, data_only=True)
    if "Applications" not in workbook.sheetnames:
        raise SystemExit(f"{path} has no 'Applications' sheet.")
    sheet = workbook["Applications"]

    changed = unchanged = rejected = 0
    init_db()
    with get_connection() as conn:
        for row in sheet.iter_rows(min_row=2, values_only=True):
            if not row or row[0] is None:
                continue
            try:
                job_id = int(row[0])
            except (TypeError, ValueError):
                continue
            status = str(row[5] or "").strip().lower()
            if status not in STATUSES:
                if status:
                    logger.warning("Job %s: ignoring unknown status %r", job_id, status)
                    rejected += 1
                continue

            # 'discovered' is the export's default for a job with no application
            # row - it is never a status the user deliberately chose, so it must
            # never round-trip. Writing it back would let a stale sheet cell
            # (exported while the job was still just discovered) overwrite a real
            # 'applied'/'tailored' status the pipeline set afterwards. Skip it.
            if status == "discovered":
                unchanged += 1
                continue

            current = conn.execute(
                "SELECT status FROM applications WHERE job_id = ?", (job_id,)
            ).fetchone()

            # No application row yet, and the user set a real status - they
            # applied to a discovered job by hand. Create the row so the edit
            # sticks instead of reverting to 'discovered' on the next export.
            if current is None:
                job = conn.execute(
                    "SELECT company, title, source FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
                if job is None:
                    unchanged += 1
                    continue
                applied_at = (
                    datetime.now(timezone.utc).isoformat(timespec="seconds")
                    if status == "applied" else None
                )
                conn.execute(
                    """
                    INSERT INTO applications
                        (job_id, company, role, source, status, applied_at, notes)
                    VALUES (?, ?, ?, ?, ?, ?, 'Marked by hand in the tracker.')
                    """,
                    (job_id, job["company"], job["title"], job["source"],
                     status, applied_at),
                )
                changed += 1
                continue

            if current["status"] == status:
                unchanged += 1
                continue

            # Refuse a status change that would move the row backward in the
            # pipeline (e.g. 'applied' -> 'tailored'). The sheet has no
            # version stamp, so there is no way to tell "the user deliberately
            # typed this" apart from "this export predates a real submit that
            # happened after it" - and in practice it is almost always the
            # latter. Found live 12 Sep 2026: syncing a sheet exported before
            # a Naukri apply run flipped 451 freshly-'applied' rows back to
            # 'tailored', silently erasing real applications from the count.
            # 'rejected' is exempt - it is a real-world outcome, not a rank.
            if (
                status != "rejected"
                and STATUS_RANK.get(status, 0) < STATUS_RANK.get(current["status"], 0)
            ):
                logger.warning(
                    "Job %s: refusing to move status %r -> %r (stale sheet?)",
                    job_id, current["status"], status,
                )
                unchanged += 1
                continue

            # Reaching 'applied' by hand still needs a timestamp, or the row
            # counts as applied everywhere but has no date to age from.
            applied_at = (
                datetime.now(timezone.utc).isoformat(timespec="seconds")
                if status == "applied" else None
            )
            conn.execute(
                """
                UPDATE applications
                   SET status = ?,
                       applied_at = COALESCE(applied_at, ?)
                 WHERE job_id = ?
                """,
                (status, applied_at, job_id),
            )
            changed += 1

    logger.info("Synced: %d changed, %d unchanged, %d ignored", changed, unchanged, rejected)
    return {"changed": changed, "unchanged": unchanged, "ignored": rejected}


def refresh(path: Path | None = None, settings: Settings | None = None) -> Path | None:
    """
    Bring the workbook up to date after an application run.

    Syncs first, then exports. The order is the whole point: a plain re-export
    would overwrite a Status the user had just typed - "interview" replaced by
    the database's stale "applied" - so their edits are read in before the file
    is regenerated around them.

    Never raises. A tracker problem must not fail an application that already
    went out, so failures are logged and the caller carries on.
    """
    settings = settings or get_settings()
    path = path or settings.paths.output / "application_tracker.xlsx"
    try:
        if path.exists():
            sync_back(path, settings)
        return export(path, settings)
    except Exception as exc:
        logger.warning("Could not refresh the tracker at %s (%s)", path, exc)
        return None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export the application tracker to Excel, or sync status edits back.",
        epilog=(
            "Only the Status column round-trips. Every other column is rebuilt from "
            "the database on each export."
        ),
    )
    parser.add_argument("--output", type=Path, help="Where to write the workbook.")
    parser.add_argument(
        "--sync", action="store_true",
        help="Read the Status column from an existing workbook back into the database.",
    )
    args = parser.parse_args()

    if args.sync:
        result = sync_back(args.output)
        print(
            f"Synced from the workbook: {result['changed']} status change(s), "
            f"{result['unchanged']} unchanged, {result['ignored']} ignored."
        )
        return

    path = export(args.output)
    print(f"\nTracker written to {path}")
    print("Edit the yellow Status column, then run:")
    print("  python -m agents.tracker_agent --sync")


if __name__ == "__main__":
    main()
