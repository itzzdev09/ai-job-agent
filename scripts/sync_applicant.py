"""
Keep the applicant details in config.yaml matching the resume.

The resume is the source of truth for who the candidate is. This checks
config against it and, with --write, corrects it - editing only the values of
the fields the resume states, so every comment and every other setting in
config.yaml is left exactly as it was.

    python -m scripts.sync_applicant           # report differences
    python -m scripts.sync_applicant --write   # correct them

Fields the resume does not state (location, notice period, work authorisation)
are never touched: those are answers the candidate gives a form, not claims the
resume makes, and inventing them is exactly what this project refuses to do.

Run with: python -m scripts.sync_applicant
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from agents.resume_contact import ResumeContact, compare, load_contact
from config.logger import get_logger
from config.settings import CONFIG_YAML_PATH, get_settings

logger = get_logger(__name__)

# Keys under `applicant:` that come from the resume, plus where the sending
# name lives. Everything else in config is left alone.
RESUME_BACKED_KEYS = ("full_name", "email", "phone", "linkedin", "github", "portfolio")


def block_span(lines: list[str], header: str) -> tuple[int, int]:
    """
    Line range of a top-level YAML block, from its header to the next one.

    Located by indentation rather than parsed, because rewriting config.yaml
    through a YAML library would strip every explanatory comment in it.
    """
    start = next(
        (index for index, line in enumerate(lines) if line.rstrip() == f"{header}:"), -1
    )
    if start == -1:
        return -1, -1

    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.startswith((" ", "\t", "#")):
            return start, index
    return start, len(lines)


def set_value(lines: list[str], start: int, end: int, key: str, value: str) -> bool:
    """Replace one key's value inside a block. Returns True if it changed."""
    pattern = re.compile(rf'^(\s*{re.escape(key)}\s*:\s*)(.*?)(\s*(?:#.*)?)$')
    for index in range(start, end):
        match = pattern.match(lines[index])
        if match:
            replacement = f'{match.group(1)}"{value}"{match.group(3)}'
            if lines[index] == replacement:
                return False
            lines[index] = replacement
            return True
    return False


def apply_contact(contact: ResumeContact, path: Path) -> list[str]:
    """Write resume-backed values into config.yaml. Returns the keys changed."""
    lines = path.read_text(encoding="utf-8").splitlines()

    applicant_start, applicant_end = block_span(lines, "applicant")
    if applicant_start == -1:
        raise SystemExit("No `applicant:` block found in config/config.yaml")

    changed: list[str] = []
    for key in RESUME_BACKED_KEYS:
        value = getattr(contact, key).strip()
        if value and set_value(lines, applicant_start, applicant_end, key, value):
            changed.append(f"applicant.{key}")

    # Outgoing mail should carry the same name the resume does.
    email_start, email_end = block_span(lines, "email")
    if email_start != -1 and contact.full_name:
        if set_value(lines, email_start, email_end, "from_name", contact.full_name):
            changed.append("email.from_name")

    if changed:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check (or correct) config.yaml against the resume."
    )
    parser.add_argument("--write", action="store_true", help="Correct config.yaml in place.")
    args = parser.parse_args()

    settings = get_settings()
    contact = load_contact()

    print(f"\nFrom {settings.paths.resume_source.name}:\n")
    for key in RESUME_BACKED_KEYS:
        value = getattr(contact, key) or "(not stated)"
        print(f"  {key:<12} {value}")

    unstated = contact.missing()
    if unstated:
        print(f"\n  Not in the resume header: {', '.join(unstated)}")

    differences = compare(contact, settings.applicant)
    if not differences:
        print("\nconfig.yaml already matches the resume.")
        return

    print(f"\n{len(differences)} field(s) disagree with the resume:\n")
    for key, (resume_value, config_value) in differences.items():
        print(f"  {key}")
        print(f"    resume: {resume_value}")
        print(f"    config: {config_value or '(empty)'}")

    if not args.write:
        print("\nRun with --write to correct config.yaml.")
        return

    changed = apply_contact(contact, CONFIG_YAML_PATH)
    print(f"\nUpdated {len(changed)} setting(s): {', '.join(changed)}")
    print("Comments and every other setting were left untouched.")


if __name__ == "__main__":
    main()
