"""
Resume tailoring agent.

Takes a job description (or a role family, for cold outreach where no listing
exists), asks Claude to rewrite only the editable spans of main.tex, validates
the result, and applies it.

Why validation is a separate layer
----------------------------------
The prompt tells the model not to fabricate. That is necessary but not
sufficient - a prompt is a request, not a guarantee. Everything the model
returns is therefore checked mechanically before it touches the resume:

- bullet count must match exactly (no merging, splitting, or inventing)
- numbers in the original must survive unchanged (no inflated metrics)
- skills must be a strict permutation (no invented technologies)
- LaTeX must be balanced and use only whitelisted commands
- length must not grow beyond tolerance (protects the one-page rule)

A failed check rejects the tailoring rather than writing a bad resume.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from config.logger import get_logger
from config.settings import get_settings

from .llm import LLMUnavailable, build_prompt, complete, describe_backend, parse_into
from .resume_model import EditPolicy, ResumeDocument, load_resume

logger = get_logger(__name__)

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "tailor_resume.md"

# LaTeX commands a tailored bullet is allowed to contain. Anything else means
# the model invented markup, which risks breaking compilation or the template.
ALLOWED_LATEX_COMMANDS = {"textbf", "href", "%", "&", "_", "$", "#", "{", "}", "textit"}

# Length control protects the one-page rule at the text level.
#
# Two limits, because they measure different things. Per bullet, a purely
# proportional cap is too tight on short bullets - 10% of a 50-character
# bullet is 5 characters, which rejects reasonable rewording - so a small
# absolute allowance runs alongside it. The aggregate cap is the one that
# actually tracks page count, and it is stricter: individual bullets may
# breathe, but the resume as a whole may not grow.
LENGTH_TOLERANCE = 1.10
LENGTH_ABSOLUTE_SLACK = 12
TOTAL_LENGTH_TOLERANCE = 1.02

# Model comes from config (llm.model) so it can be switched without code edits.
# Any model requires credentials — the API key authenticates to the API, it is
# not tied to a particular model.


def max_allowed_length(original: str) -> int:
    return max(int(len(original) * LENGTH_TOLERANCE), len(original) + LENGTH_ABSOLUTE_SLACK)

MODEL = "claude-opus-5"


# ---------- structured output schema ----------

class TailoredBullet(BaseModel):
    index: int = Field(description="Zero-based index of the bullet being rewritten.")
    text: str = Field(description="Rewritten LaTeX bullet text, same facts as the original.")


class SkillOrder(BaseModel):
    category: str = Field(description="Skill category name, exactly as given.")
    items: list[str] = Field(description="The same skills, reordered by relevance.")


class TailoringResult(BaseModel):
    summary: str = Field(description="Rewritten profile summary, same facts.")
    bullets: list[TailoredBullet]
    skills: list[SkillOrder]
    rationale: str = Field(description="One or two sentences on what was emphasized and why.")


# ---------- validation ----------

@dataclass
class ValidationReport:
    errors: list[str]

    @property
    def ok(self) -> bool:
        return not self.errors


def extract_numbers(text: str) -> list[str]:
    """
    Pull every numeric figure out of a bullet, for before/after comparison.

    Digits attached to a letter are part of an identifier, not a metric —
    "F1-score", "L2", and "SDE-3" must not register as claims, or every
    rewrite touching them would be rejected as a changed metric.
    """
    return re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?", text)


def latex_commands(text: str) -> set[str]:
    """Every `\\command` token used in the text."""
    return set(re.findall(r"\\([a-zA-Z]+|[^a-zA-Z])", text))


def braces_balanced(text: str) -> bool:
    depth = 0
    i = 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0


def validate_bullet(original: str, rewritten: str, index: int) -> list[str]:
    """Mechanical checks on one rewritten bullet. Returns a list of problems."""
    errors: list[str] = []
    label = f"bullet {index}"

    if not rewritten.strip():
        return [f"{label}: rewritten text is empty"]

    if not braces_balanced(rewritten):
        errors.append(f"{label}: unbalanced braces would break LaTeX compilation")

    used = latex_commands(rewritten)
    disallowed = used - ALLOWED_LATEX_COMMANDS
    if disallowed:
        errors.append(f"{label}: introduced disallowed LaTeX command(s): {sorted(disallowed)}")

    original_numbers = sorted(extract_numbers(original))
    rewritten_numbers = sorted(extract_numbers(rewritten))
    if original_numbers != rewritten_numbers:
        errors.append(
            f"{label}: numbers changed - original {original_numbers} vs rewritten "
            f"{rewritten_numbers}. Metrics must survive tailoring unchanged."
        )

    limit = max_allowed_length(original)
    if len(rewritten) > limit:
        errors.append(
            f"{label}: grew from {len(original)} to {len(rewritten)} chars "
            f"(limit {limit}) - risks pushing past one page"
        )

    # Bare % or & would be a LaTeX syntax error; they must be escaped.
    for char in ("%", "&"):
        if re.search(rf"(?<!\\){re.escape(char)}", rewritten):
            errors.append(f"{label}: unescaped '{char}' - must be written as '\\{char}'")

    return errors


def validate(document: ResumeDocument, result: TailoringResult) -> ValidationReport:
    """Check a full tailoring result against the source resume."""
    errors: list[str] = []
    originals = document.editable_bullets

    if len(result.bullets) != len(originals):
        errors.append(
            f"bullet count mismatch: resume has {len(originals)}, model returned "
            f"{len(result.bullets)}. Bullets must not be merged, split, or invented."
        )
        return ValidationReport(errors)

    seen = {bullet.index for bullet in result.bullets}
    if seen != set(range(len(originals))):
        errors.append(f"bullet indices must be 0..{len(originals) - 1} exactly once, got {sorted(seen)}")
        return ValidationReport(errors)

    for bullet in result.bullets:
        errors.extend(validate_bullet(originals[bullet.index].content, bullet.text, bullet.index))

    # Skills: must be a strict permutation per category (no invented skills).
    skills_section = document.get_section("Skills")
    if skills_section:
        by_name = {category.name: category for category in skills_section.skills}
        for order in result.skills:
            category = by_name.get(order.category)
            if category is None:
                errors.append(f"unknown skill category '{order.category}'")
                continue
            if sorted(order.items) != sorted(category.items):
                added = sorted(set(order.items) - set(category.items))
                removed = sorted(set(category.items) - set(order.items))
                errors.append(
                    f"skill category '{order.category}' is not a permutation "
                    f"(added {added}, removed {removed})"
                )

    summary_section = document.get_section("Profile Summary")
    original_summary = ""
    if summary_section and summary_section.prose:
        original_summary = summary_section.prose.content
        if len(result.summary) > max_allowed_length(original_summary):
            errors.append(
                f"summary grew from {len(original_summary)} to {len(result.summary)} chars "
                "- risks pushing past one page"
            )
        if not braces_balanced(result.summary):
            errors.append("summary: unbalanced braces would break LaTeX compilation")

    # The aggregate check is the real one-page proxy: per-bullet slack is
    # forgiving, but the sum of all editable content must not grow.
    original_total = sum(len(b.content) for b in originals) + len(original_summary)
    new_total = sum(len(b.text) for b in result.bullets) + len(result.summary)
    if new_total > original_total * TOTAL_LENGTH_TOLERANCE:
        errors.append(
            f"total content grew from {original_total} to {new_total} chars "
            f"(limit {int(original_total * TOTAL_LENGTH_TOLERANCE)}) - "
            "the resume must not get longer than one page"
        )

    return ValidationReport(errors)


# ---------- applying ----------

def apply(document: ResumeDocument, result: TailoringResult) -> None:
    """Stage every validated edit onto the document. Call render() to get the result."""
    originals = document.editable_bullets
    for bullet in result.bullets:
        document.stage_edit(originals[bullet.index].span, bullet.text)

    summary_section = document.get_section("Profile Summary")
    if summary_section and summary_section.prose:
        document.stage_edit(summary_section.prose.span, result.summary)

    skills_section = document.get_section("Skills")
    if skills_section:
        by_name = {category.name: category for category in skills_section.skills}
        for order in result.skills:
            category = by_name.get(order.category)
            if category is not None:
                document.reorder_skills(category, order.items)


# ---------- the LLM call ----------

def build_user_message(document: ResumeDocument, target: str) -> str:
    """
    Assemble the editable content plus the target description into one prompt.

    Every length budget is stated per item, because the validator enforces them
    to the character and the model cannot hit a limit it was never told. Without
    these numbers it writes naturally longer bullets and *every* tailoring
    attempt is rejected - the guardrail holds, but the stage never succeeds.
    """
    lines = [f"# Target\n\n{target}\n", "# Current resume content (the only editable parts)\n"]

    summary_section = document.get_section("Profile Summary")
    original_summary = ""
    if summary_section and summary_section.prose:
        original_summary = summary_section.prose.content
        lines.append(
            f"## Profile Summary (max {max_allowed_length(original_summary)} characters, "
            f"currently {len(original_summary)})\n\n{original_summary}\n"
        )

    lines.append("## Bullets\n")
    lines.append(
        "Rewrite each bullet within its stated character limit. These are hard "
        "limits, checked mechanically - a bullet over its limit is rejected and "
        "the whole tailoring is discarded.\n"
    )
    for index, bullet in enumerate(document.editable_bullets):
        limit = max_allowed_length(bullet.content)
        lines.append(
            f"[{index}] (max {limit} chars, currently {len(bullet.content)})\n{bullet.content}"
        )

    # The aggregate cap is stricter than the per-bullet ones and is the real
    # one-page proxy, so it has to be stated separately or the model spends
    # every bullet's individual allowance and busts the total.
    originals_total = sum(len(b.content) for b in document.editable_bullets) + len(original_summary)
    lines.append(
        f"\n**Total budget:** all rewritten bullets plus the summary must come to "
        f"at most {int(originals_total * TOTAL_LENGTH_TOLERANCE)} characters "
        f"(currently {originals_total}). Staying under each individual limit is not "
        f"enough - the total is what keeps the resume on one page, so most bullets "
        f"should end up the same length or shorter, not at their maximum."
    )

    skills_section = document.get_section("Skills")
    if skills_section:
        lines.append("\n## Skills (reorder only)\n")
        for category in skills_section.skills:
            lines.append(f"{category.name}: {', '.join(category.items)}")

    lines.append(
        "\nReturn every bullet by its index, the rewritten summary, and each skill "
        "category reordered by relevance to the target."
    )
    return "\n".join(lines)


def write_manual_request(document: ResumeDocument, target: str, path: Path) -> Path:
    """
    Write a ready-to-paste prompt for running the tailoring by hand.

    Manual mode exists because tailoring is low-volume: an outreach-first
    strategy needs a handful of role-family resume variants, not one per
    application. Every guardrail still applies — only the API call moves out
    of the pipeline, never the validation.
    """
    schema = json.dumps(TailoringResult.model_json_schema(), indent=2)
    body = "\n".join(
        [
            "# Resume tailoring request",
            "",
            "Paste everything below into Claude, then save its JSON reply and pass it",
            "back with `--response <file>`.",
            "",
            "---",
            "",
            PROMPT_PATH.read_text(encoding="utf-8"),
            "",
            "---",
            "",
            build_user_message(document, target),
            "",
            "---",
            "",
            "## Required output format",
            "",
            "Reply with JSON only — no prose, no markdown fence — matching this schema:",
            "",
            "```json",
            schema,
            "```",
        ]
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def parse_manual_response(raw: str) -> TailoringResult:
    """
    Parse a hand-pasted model reply into a TailoringResult.

    Tolerates the common shapes a copy-paste produces: a bare JSON object, a
    ```json fenced block, or surrounding prose.
    """
    return parse_into(raw, TailoringResult)


def tailor_from_response(
    raw: str, document: ResumeDocument | None = None
) -> tuple[ResumeDocument, TailoringResult]:
    """Validate and apply a manually-obtained tailoring response."""
    document = document or load_resume()
    result = parse_manual_response(raw)

    report = validate(document, result)
    if not report.ok:
        for error in report.errors:
            logger.error("Tailoring rejected: %s", error)
        raise ValueError(f"Tailoring failed validation with {len(report.errors)} error(s)")

    apply(document, result)
    logger.info("Tailoring applied. Rationale: %s", result.rationale)
    return document, result


def tailor(target: str, document: ResumeDocument | None = None) -> tuple[ResumeDocument, TailoringResult]:
    """
    Tailor the resume toward `target` (a job description, or a role family).

    Raises ValueError if the model's output fails validation - a bad tailoring
    is never written to disk.
    """
    settings = get_settings()
    document = document or load_resume()

    result = complete(
        PROMPT_PATH.read_text(encoding="utf-8"),
        build_user_message(document, target),
        TailoringResult,
        settings,
    )

    report = validate(document, result)
    if not report.ok:
        for error in report.errors:
            logger.error("Tailoring rejected: %s", error)
        raise ValueError(f"Tailoring failed validation with {len(report.errors)} error(s)")

    apply(document, result)
    logger.info("Tailoring applied. Rationale: %s", result.rationale)
    return document, result


def resolve_target(args) -> tuple[str, str]:
    """Turn CLI args into (target description, filename slug)."""
    if args.job_id:
        from database.db import get_connection

        with get_connection() as conn:
            row = conn.execute(
                "SELECT title, company, description FROM jobs WHERE id = ?", (args.job_id,)
            ).fetchone()
        if row is None:
            raise SystemExit(f"No job with id {args.job_id}")
        return f"{row['title']} at {row['company']}\n\n{row['description']}", f"job_{args.job_id}"

    slug = re.sub(r"[^a-z0-9]+", "_", args.role.lower()).strip("_")
    return f"A {args.role} role. No specific job description available.", slug


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Tailor main.tex toward a job or role.",
        epilog=(
            "Manual mode (no API key): run with --manual to generate a prompt file, "
            "paste it into Claude, save the JSON reply, then re-run with "
            "--manual --response <file>."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--job-id", type=int, help="Tailor against a stored job's description.")
    group.add_argument("--role", type=str, help="Tailor against a role family (for cold outreach).")
    parser.add_argument("--out", type=str, default=None, help="Where to write the tailored .tex")
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Run without an API key: emit a prompt file, then accept a pasted reply.",
    )
    parser.add_argument(
        "--response",
        type=str,
        default=None,
        help="Path to the saved model reply (used with --manual).",
    )
    args = parser.parse_args()

    settings = get_settings()
    target, slug = resolve_target(args)
    out_path = Path(args.out) if args.out else settings.paths.output / f"main_{slug}.tex"

    if args.manual and not args.response:
        # Step 1: emit the prompt for the user to run by hand.
        request_path = settings.paths.output / f"tailor_request_{slug}.md"
        write_manual_request(load_resume(), target, request_path)
        print(f"\nStep 1 of 2 — prompt written to:\n  {request_path}\n")
        print("Paste its contents into Claude, save the JSON reply to a file, then run:\n")
        print(f'  python -m agents.tailor_agent --role "{args.role or ""}" '
              f"--manual --response <reply.json>\n")
        return

    if args.manual:
        # Step 2: validate and apply the pasted reply.
        raw = Path(args.response).read_text(encoding="utf-8")
        document, result = tailor_from_response(raw)
    else:
        document, result = tailor(target)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(document.render(), encoding="utf-8")
    print(f"\nTailored resume written to {out_path}")
    print(f"Rationale: {result.rationale}")
    print("\nNext: compile it to PDF and verify the page count with:")
    print(f"  python -m agents.compile_agent --tex {out_path} --slug {slug}")


if __name__ == "__main__":
    main()
