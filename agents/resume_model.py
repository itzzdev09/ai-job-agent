"""
Structural model of the LaTeX resume (resumes/main.tex).

Design intent
-------------
This is deliberately NOT a general LaTeX parser. LaTeX is effectively
unparseable by regex, and trying would be fragile. Instead this is a
*locator*: it finds the small set of content spans that are safe to edit,
records their character offsets, and treats every other byte of the file as
opaque, untouchable text.

Two consequences fall out of that choice, and both are safety properties:

1. Round-trip fidelity. Parsing and re-rendering without edits returns the
   source byte-for-byte. Any diff against the original is therefore exactly
   and only what we deliberately changed - never parser damage to your
   template, margins, fonts, or spacing.

2. Truthfulness is enforced structurally, not by prompt. Sections that carry
   verifiable facts (Education, Certifications) and the locked fields of
   Experience entries (company, title, dates) have no editable span at all,
   so the tailoring agent has no mechanism to alter them even if a model
   tried to. "Never fabricate" is a property of the code, not a request in
   a prompt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class EditPolicy(Enum):
    """How much of a section the tailoring agent is allowed to change."""

    LOCKED = "locked"                    # no edits of any kind
    PROSE_EDITABLE = "prose_editable"    # free-text body may be rewritten
    BULLETS_EDITABLE = "bullets_editable"  # \resumeItem text may be rewritten/reordered
    LIST_REORDERABLE = "list_reorderable"  # skill lists may be reordered, not added to


# Verifiable-fact sections are locked outright. Anything not listed here
# defaults to LOCKED, so a newly added section is safe until explicitly opened up.
SECTION_POLICIES: dict[str, EditPolicy] = {
    "Profile Summary": EditPolicy.PROSE_EDITABLE,
    "Education": EditPolicy.LOCKED,
    "Experience": EditPolicy.BULLETS_EDITABLE,
    "Projects": EditPolicy.BULLETS_EDITABLE,
    "Skills": EditPolicy.LIST_REORDERABLE,
    "Certifications \\& Achievements": EditPolicy.LOCKED,
}


@dataclass
class Span:
    """An editable region of the source, addressed by character offset."""

    start: int
    end: int

    def text(self, source: str) -> str:
        return source[self.start : self.end]


@dataclass
class Bullet:
    """A single \\resumeItem{...}; `span` covers the inner text only."""

    span: Span
    content: str


@dataclass
class Entry:
    """
    A \\resumeSubheading or \\resumeProjectHeading plus its bullet list.

    `locked_fields` holds the heading arguments (company, dates, role,
    certificate link). They are captured for reading and validation only -
    no span is exposed for them, so they cannot be written.
    """

    kind: str  # "subheading" | "project"
    locked_fields: list[str]
    bullets: list[Bullet] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.locked_fields[0] if self.locked_fields else ""


@dataclass
class SkillCategory:
    """
    One `\\textbf{Category:} a, b, c` line.

    The category label is locked; only the item list has a writable span, and
    reordering is validated as a permutation - so skills can be resurfaced for
    ATS relevance but never invented.
    """

    name: str
    span: Span
    items: list[str]


@dataclass
class Section:
    title: str
    policy: EditPolicy
    body_span: Span
    entries: list[Entry] = field(default_factory=list)
    prose: Bullet | None = None  # only set for PROSE_EDITABLE sections
    skills: list[SkillCategory] = field(default_factory=list)  # only for LIST_REORDERABLE

    @property
    def is_editable(self) -> bool:
        return self.policy is not EditPolicy.LOCKED


def find_matching_brace(source: str, open_index: int) -> int:
    """
    Return the index of the '}' matching the '{' at `open_index`.

    Handles nesting and LaTeX escapes, so `\\resumeItem{... \\textbf{12\\%} ...}`
    resolves to the correct closing brace rather than stopping at the first one.
    """
    if source[open_index] != "{":
        raise ValueError(f"Expected '{{' at index {open_index}, found {source[open_index]!r}")

    depth = 0
    i = open_index
    while i < len(source):
        char = source[i]
        if char == "\\":
            i += 2  # skip the escaped character
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"Unbalanced braces starting at index {open_index}")


def _read_brace_group(source: str, index: int) -> tuple[str, int]:
    """Read one {...} group starting at/after `index`; return (inner_text, index_after)."""
    while index < len(source) and source[index] in " \t\r\n":
        index += 1
    if index >= len(source) or source[index] != "{":
        raise ValueError(f"Expected a brace group at index {index}")
    close = find_matching_brace(source, index)
    return source[index + 1 : close], close + 1


class ResumeDocument:
    """
    Parsed view of main.tex with staged, span-based edits.

    Edits are queued rather than applied immediately, then written back
    right-to-left in render() so earlier offsets stay valid.
    """

    def __init__(self, source: str, path: Path | None = None) -> None:
        self.source = source
        self.path = path
        self.sections: list[Section] = []
        self._edits: list[tuple[Span, str]] = []
        self._parse()

    # ---------- parsing ----------

    def _parse(self) -> None:
        section_starts: list[tuple[int, str, int]] = []  # (marker_pos, title, body_start)
        cursor = 0
        while True:
            marker = self.source.find("\\section{", cursor)
            if marker == -1:
                break
            brace_open = marker + len("\\section")
            title_close = find_matching_brace(self.source, brace_open)
            title = self.source[brace_open + 1 : title_close]
            section_starts.append((marker, title, title_close + 1))
            cursor = title_close + 1

        document_end = self.source.find("\\end{document}")
        if document_end == -1:
            document_end = len(self.source)

        for i, (_, title, body_start) in enumerate(section_starts):
            body_end = section_starts[i + 1][0] if i + 1 < len(section_starts) else document_end
            policy = SECTION_POLICIES.get(title, EditPolicy.LOCKED)
            section = Section(
                title=title,
                policy=policy,
                body_span=Span(body_start, body_end),
            )
            if policy is EditPolicy.PROSE_EDITABLE:
                section.prose = self._parse_prose(body_start, body_end)
            elif policy is EditPolicy.BULLETS_EDITABLE:
                section.entries = self._parse_entries(body_start, body_end)
            elif policy is EditPolicy.LIST_REORDERABLE:
                section.skills = self._parse_skills(body_start, body_end)
            self.sections.append(section)

    def _parse_prose(self, start: int, end: int) -> Bullet | None:
        """Profile Summary is a bare \\small{...} block; capture its inner text."""
        marker = self.source.find("\\small{", start)
        if marker == -1 or marker >= end:
            return None
        brace_open = marker + len("\\small")
        close = find_matching_brace(self.source, brace_open)
        span = Span(brace_open + 1, close)
        return Bullet(span=span, content=span.text(self.source))

    def _parse_entries(self, start: int, end: int) -> list[Entry]:
        """Find heading commands in a section and attach the bullets that follow each."""
        headings = [("\\resumeSubheading", "subheading", 4), ("\\resumeProjectHeading", "project", 3)]
        found: list[tuple[int, str, int]] = []
        for command, kind, arity in headings:
            cursor = start
            while True:
                pos = self.source.find(command, cursor)
                if pos == -1 or pos >= end:
                    break
                found.append((pos, kind, arity))
                cursor = pos + len(command)
        found.sort()

        entries: list[Entry] = []
        for i, (pos, kind, arity) in enumerate(found):
            command_len = len("\\resumeSubheading") if kind == "subheading" else len("\\resumeProjectHeading")
            index = pos + command_len
            locked_fields: list[str] = []
            for _ in range(arity):
                value, index = _read_brace_group(self.source, index)
                locked_fields.append(value)

            entry_end = found[i + 1][0] if i + 1 < len(found) else end
            entries.append(
                Entry(
                    kind=kind,
                    locked_fields=locked_fields,
                    bullets=self._parse_bullets(index, entry_end),
                )
            )
        return entries

    def _parse_skills(self, start: int, end: int) -> list[SkillCategory]:
        """
        Parse `\\textbf{Category:} a, b, c` lines.

        The writable span covers only the comma-separated items, stopping
        before the trailing `\\\\` line break so LaTeX structure stays intact.
        """
        categories: list[SkillCategory] = []
        cursor = start
        while True:
            marker = self.source.find("\\textbf{", cursor)
            if marker == -1 or marker >= end:
                break
            brace_open = marker + len("\\textbf")
            close = find_matching_brace(self.source, brace_open)
            name = self.source[brace_open + 1 : close].rstrip(":")

            items_start = close + 1
            line_break = self.source.find("\\\\", items_start)
            block_end = self.source.find("}}", items_start)
            stop_candidates = [pos for pos in (line_break, block_end) if pos != -1 and pos < end]
            items_end = min(stop_candidates) if stop_candidates else end

            raw_items = self.source[items_start:items_end]
            stripped = raw_items.strip()
            leading = len(raw_items) - len(raw_items.lstrip())
            span = Span(items_start + leading, items_start + leading + len(stripped))

            categories.append(
                SkillCategory(
                    name=name,
                    span=span,
                    items=[item.strip() for item in stripped.split(",") if item.strip()],
                )
            )
            cursor = items_end + 1
        return categories

    def _parse_bullets(self, start: int, end: int) -> list[Bullet]:
        bullets: list[Bullet] = []
        cursor = start
        while True:
            pos = self.source.find("\\resumeItem{", cursor)
            if pos == -1 or pos >= end:
                break
            brace_open = pos + len("\\resumeItem")
            close = find_matching_brace(self.source, brace_open)
            span = Span(brace_open + 1, close)
            bullets.append(Bullet(span=span, content=span.text(self.source)))
            cursor = close + 1
        return bullets

    # ---------- editing ----------

    def get_section(self, title: str) -> Section | None:
        return next((s for s in self.sections if s.title == title), None)

    def stage_edit(self, span: Span, new_text: str) -> None:
        """Queue a replacement for an editable span. Applied on render()."""
        self._edits.append((span, new_text))

    def render(self) -> str:
        """Rebuild the document with staged edits applied (byte-identical if none)."""
        result = self.source
        for span, new_text in sorted(self._edits, key=lambda e: e[0].start, reverse=True):
            result = result[: span.start] + new_text + result[span.end :]
        return result

    def reorder_skills(self, category: SkillCategory, new_order: list[str]) -> None:
        """
        Stage a reordering of one skill category.

        Rejects anything that isn't a strict permutation of the existing items,
        so this can resurface relevant skills but can never add, drop, or
        reword one.
        """
        if sorted(new_order) != sorted(category.items):
            added = set(new_order) - set(category.items)
            removed = set(category.items) - set(new_order)
            raise ValueError(
                f"Skill reordering for {category.name!r} must be a permutation. "
                f"Added: {sorted(added)}, removed: {sorted(removed)}"
            )
        self.stage_edit(category.span, ", ".join(new_order))

    @property
    def editable_bullets(self) -> list[Bullet]:
        """Every bullet the tailoring agent is permitted to rewrite."""
        return [
            bullet
            for section in self.sections
            if section.policy is EditPolicy.BULLETS_EDITABLE
            for entry in section.entries
            for bullet in entry.bullets
        ]


def load_resume(path: Path | None = None) -> ResumeDocument:
    """Load and parse main.tex (defaults to the configured resume_source)."""
    if path is None:
        from config.settings import get_settings

        path = get_settings().paths.resume_source
    source = path.read_text(encoding="utf-8")
    return ResumeDocument(source=source, path=path)
