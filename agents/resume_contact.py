"""
Read the candidate's real contact details out of main.tex.

The resume is the single source of truth for who the candidate is. Every other
place these details appear - the `applicant:` block that fills application
forms, the From name on outgoing mail, the signature at the bottom of a cold
email - is a copy, and copies drift. A phone number updated in the resume but
not in config means the agent types a stale number into an application form,
and nobody notices until a recruiter cannot reach him.

So the details are parsed from the resume header and everything else is checked
against them. Only the header block is read: the body is full of hrefs to
certificates and project repositories, and the first github.com link in the
file belongs to a project, not to the candidate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from pathlib import Path

from config.settings import ApplicantSettings, get_settings

# The header lives between \begin{center} and \end{center} at the top.
HEADER_BLOCK = re.compile(r"\\begin\{center\}(.*?)\\end\{center\}", re.DOTALL)

NAME_PATTERN = re.compile(r"\\bfseries\s+([^}\\]+?)\s*\}")
MAILTO_PATTERN = re.compile(r"\\href\{mailto:([^}]+)\}")
PHONE_PATTERN = re.compile(r"(\+?\d{1,3}[\s\-]?\d{5}[\s\-]?\d{5}|\+?\d{10,13})")
HREF_PATTERN = re.compile(r"\\href\{(https?://[^}]+)\}")


@dataclass(frozen=True)
class ResumeContact:
    """Contact details exactly as the resume states them."""

    full_name: str = ""
    email: str = ""
    phone: str = ""
    linkedin: str = ""
    github: str = ""
    portfolio: str = ""

    def missing(self) -> list[str]:
        """Fields the resume header does not state."""
        return sorted(
            field.name for field in fields(self) if not getattr(self, field.name).strip()
        )


def extract_contact(tex: str) -> ResumeContact:
    """Parse the contact details out of a resume's header block."""
    match = HEADER_BLOCK.search(tex)
    header = match.group(1) if match else tex[:1500]

    name = ""
    name_match = NAME_PATTERN.search(header)
    if name_match:
        name = " ".join(name_match.group(1).split())

    email = ""
    email_match = MAILTO_PATTERN.search(header)
    if email_match:
        email = email_match.group(1).strip()

    phone = ""
    # Strip LaTeX escapes so "\$|\$" separators don't look like digits.
    plain = re.sub(r"\\[a-zA-Z]+|[${}|]", " ", header)
    phone_match = PHONE_PATTERN.search(plain)
    if phone_match:
        phone = " ".join(phone_match.group(1).split())

    linkedin = github = portfolio = ""
    for url in HREF_PATTERN.findall(header):
        lowered = url.lower()
        if "linkedin.com" in lowered and not linkedin:
            linkedin = url
        elif "github.com" in lowered and not github:
            github = url
        elif not portfolio:
            portfolio = url

    return ResumeContact(
        full_name=name, email=email, phone=phone,
        linkedin=linkedin, github=github, portfolio=portfolio,
    )


def load_contact(path: Path | None = None) -> ResumeContact:
    """Read contact details from the configured master resume."""
    source = path or get_settings().paths.resume_source
    if not source.exists():
        raise FileNotFoundError(f"Master resume not found at {source}")
    return extract_contact(source.read_text(encoding="utf-8"))


def compare(contact: ResumeContact, applicant: ApplicantSettings) -> dict[str, tuple[str, str]]:
    """
    Fields where config disagrees with the resume.

    Maps field -> (what the resume says, what config says). Only fields the
    resume actually states are compared: config carries answers the resume has
    no opinion on (notice period, work authorization), and those are the user's
    to set, not drift to be corrected.
    """
    differences: dict[str, tuple[str, str]] = {}
    for field in fields(contact):
        resume_value = getattr(contact, field.name).strip()
        if not resume_value:
            continue
        config_value = str(getattr(applicant, field.name, "") or "").strip()
        if _normalize(resume_value) != _normalize(config_value):
            differences[field.name] = (resume_value, config_value)
    return differences


def _normalize(value: str) -> str:
    """Compare URLs and numbers by substance, not punctuation or scheme."""
    lowered = value.lower().strip()
    lowered = re.sub(r"^https?://", "", lowered)
    return re.sub(r"[\s\-/]+", "", lowered)
