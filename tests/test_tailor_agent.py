"""
Tests for the tailoring validation layer.

These are the anti-fabrication guarantees. They run without an API key
because validation is deliberately separate from the LLM call — the model
can return anything, and these checks decide whether it reaches the resume.
"""

import pytest

from agents.resume_model import load_resume
from agents.tailor_agent import (
    SkillOrder,
    TailoredBullet,
    TailoringResult,
    apply,
    braces_balanced,
    extract_numbers,
    latex_commands,
    parse_manual_response,
    tailor_from_response,
    validate,
    validate_bullet,
    write_manual_request,
)


def passthrough_result(document) -> TailoringResult:
    """A result that returns every bullet and skill unchanged — the valid baseline."""
    skills_section = document.get_section("Skills")
    summary = document.get_section("Profile Summary").prose.content
    return TailoringResult(
        summary=summary,
        bullets=[
            TailoredBullet(index=i, text=b.content)
            for i, b in enumerate(document.editable_bullets)
        ],
        skills=[
            SkillOrder(category=c.name, items=list(c.items)) for c in skills_section.skills
        ],
        rationale="No changes.",
    )


# ---------- helpers ----------

@pytest.mark.parametrize(
    "text,expected",
    [
        ("balanced {a}", True),
        ("nested {a {b} c}", True),
        ("unclosed {a", False),
        ("extra }", False),
        (r"escaped \{ is not a brace", True),
        (r"\textbf{12\%}", True),
    ],
)
def test_braces_balanced(text, expected):
    assert braces_balanced(text) is expected


def test_extract_numbers_finds_metrics():
    text = r"Improved accuracy by \textbf{12\%} across 3 models with 98.7\% F1"
    assert extract_numbers(text) == ["12", "3", "98.7"]


def test_extract_numbers_ignores_identifiers():
    """'F1' and 'L2' are names, not claims — counting them would reject valid rewrites."""
    assert extract_numbers("F1-score and L2 regularization") == []
    assert extract_numbers("Achieved 96.4 on F1") == ["96.4"]


def test_identifier_digits_do_not_trigger_false_rejection():
    original = r"Yielded \textbf{96.4\%} F1-score on imbalanced data."
    reworded = r"Delivered \textbf{96.4\%} F1-score on imbalanced datasets."
    assert validate_bullet(original, reworded, 0) == []


def test_latex_commands_extraction():
    assert "textbf" in latex_commands(r"a \textbf{b} c")
    assert "newcommand" in latex_commands(r"\newcommand{\x}{y}")


# ---------- per-bullet validation ----------

def test_unchanged_bullet_passes():
    original = r"Cleaned \textbf{500K+ records}, improving efficiency by \textbf{12\%}."
    assert validate_bullet(original, original, 0) == []


def test_rejects_changed_metrics():
    """The core anti-fabrication check: inflated numbers must be caught."""
    original = r"Improved accuracy by \textbf{12\%}."
    inflated = r"Improved accuracy by \textbf{45\%}."
    errors = validate_bullet(original, inflated, 0)
    assert any("numbers changed" in e for e in errors)


def test_rejects_added_metrics():
    original = "Performed data cleaning using Python and Pandas."
    embellished = "Performed data cleaning on 2 million rows using Python and Pandas."
    errors = validate_bullet(original, embellished, 0)
    assert any("numbers changed" in e for e in errors)


def test_rejects_disallowed_latex_command():
    original = "Built a model."
    malicious = r"Built a model. \newcommand{\evil}{x}"
    errors = validate_bullet(original, malicious, 0)
    assert any("disallowed LaTeX command" in e for e in errors)


def test_rejects_unbalanced_braces():
    original = r"Built \textbf{a model}."
    broken = r"Built \textbf{a model."
    errors = validate_bullet(original, broken, 0)
    assert any("unbalanced braces" in e for e in errors)


def test_rejects_unescaped_percent():
    original = r"Improved by \textbf{12\%}."
    broken = r"Improved by \textbf{12%}."
    errors = validate_bullet(original, broken, 0)
    assert any("unescaped '%'" in e for e in errors)


def test_rejects_bullet_that_grows_too_long():
    """Length control is what protects the one-page rule at the text level."""
    original = "Short bullet."
    bloated = "Short bullet. " + ("padding " * 20)
    errors = validate_bullet(original, bloated, 0)
    assert any("grew from" in e for e in errors)


def test_allows_shorter_rewrite():
    original = "Performed extensive data cleaning and missing-value imputation work."
    tighter = "Performed data cleaning and missing-value imputation."
    assert validate_bullet(original, tighter, 0) == []


def test_rejects_empty_rewrite():
    errors = validate_bullet("Original text.", "   ", 0)
    assert any("empty" in e for e in errors)


# ---------- whole-result validation ----------

def test_passthrough_result_validates():
    document = load_resume()
    assert validate(document, passthrough_result(document)).ok


def test_rejects_wrong_bullet_count():
    document = load_resume()
    result = passthrough_result(document)
    result.bullets.pop()
    report = validate(document, result)
    assert not report.ok
    assert any("bullet count mismatch" in e for e in report.errors)


def test_rejects_duplicate_bullet_indices():
    document = load_resume()
    result = passthrough_result(document)
    result.bullets[1].index = 0
    report = validate(document, result)
    assert not report.ok
    assert any("indices" in e for e in report.errors)


def test_rejects_invented_skill():
    document = load_resume()
    result = passthrough_result(document)
    result.skills[0].items.append("Kubernetes")
    report = validate(document, result)
    assert not report.ok
    assert any("not a permutation" in e and "Kubernetes" in e for e in report.errors)


def test_accepts_reordered_skills():
    document = load_resume()
    result = passthrough_result(document)
    result.skills[0].items.reverse()
    assert validate(document, result).ok


def test_rejects_aggregate_growth_even_when_each_bullet_passes():
    """
    The real one-page guard: every bullet can grow a little and still pass
    individually, while the resume as a whole gets meaningfully longer.
    """
    document = load_resume()
    result = passthrough_result(document)
    for bullet in result.bullets:
        bullet.text = bullet.text + " extra."

    # Each bullet individually stays within its own slack...
    originals = document.editable_bullets
    assert all(
        validate_bullet(originals[b.index].content, b.text, b.index) == []
        for b in result.bullets
    )
    # ...but the aggregate check still catches the drift.
    report = validate(document, result)
    assert not report.ok
    assert any("total content grew" in e for e in report.errors)


def test_short_bullet_gets_absolute_slack():
    """A purely proportional cap would reject reasonable rewording of short bullets."""
    original = "Built a rent model."
    reworded = "Built a rent valuation model."
    assert validate_bullet(original, reworded, 0) == []


def test_rejects_overlong_summary():
    document = load_resume()
    result = passthrough_result(document)
    result.summary = result.summary + (" padding" * 50)
    report = validate(document, result)
    assert not report.ok
    assert any("summary grew" in e for e in report.errors)


# ---------- applying ----------

def test_apply_preserves_template_and_locked_facts():
    document = load_resume()
    result = passthrough_result(document)
    result.bullets[0].text = "Rewritten first bullet."
    result.skills[0].items.reverse()

    apply(document, result)
    rendered = document.render()

    assert "Rewritten first bullet." in rendered
    # Template, locked facts, and structure all survive.
    assert r"\addtolength{\textwidth}{1.0in}" in rendered
    assert "CGPA: 8.00/10" in rendered
    assert "Northstar Analytics Pvt Ltd" in rendered
    assert r"IBM (90.00\%)" in rendered
    assert rendered.count(r"\section") == document.source.count(r"\section")


def test_apply_with_no_changes_is_byte_identical():
    document = load_resume()
    apply(document, passthrough_result(document))
    assert document.render() == document.source


# ---------- manual mode (no API key) ----------

def test_manual_request_contains_prompt_and_schema(tmp_path):
    document = load_resume()
    path = write_manual_request(document, "Data Analyst at Acme", tmp_path / "req.md")
    body = path.read_text(encoding="utf-8")

    assert "Never fabricate" in body           # the system prompt is included
    assert "Data Analyst at Acme" in body      # the target is included
    assert "MCA candidate specializing" in body  # the resume content is included
    assert "[0]" in body and "[14]" in body    # all 15 bullets, indexed
    assert '"rationale"' in body               # the JSON schema is included


def test_parse_manual_response_accepts_bare_json():
    raw = '{"summary": "s", "bullets": [], "skills": [], "rationale": "r"}'
    assert parse_manual_response(raw).rationale == "r"


def test_parse_manual_response_strips_markdown_fence():
    """Copy-pasting from a chat almost always brings the fence along."""
    raw = '```json\n{"summary": "s", "bullets": [], "skills": [], "rationale": "r"}\n```'
    assert parse_manual_response(raw).summary == "s"


def test_parse_manual_response_ignores_surrounding_prose():
    raw = 'Here is the result:\n{"summary": "s", "bullets": [], "skills": [], "rationale": "r"}\nHope that helps!'
    assert parse_manual_response(raw).rationale == "r"


def test_parse_manual_response_rejects_non_json():
    with pytest.raises(ValueError, match="No JSON"):
        parse_manual_response("I could not complete this request.")


def test_parse_manual_response_rejects_malformed_json():
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_manual_response('{"summary": "s", "bullets": [,]}')


def test_manual_round_trip_applies_and_validates():
    """A hand-pasted reply goes through exactly the same guardrails as an API one."""
    document = load_resume()
    result = passthrough_result(document)
    # A realistic rewrite: reworded, metrics preserved, no longer than the original.
    rewritten = (
        r"Built and benchmarked \textbf{3 predictive ML models} (XGBoost, Random "
        r"Forest) for analytics, lifting baseline accuracy \textbf{12\%}."
    )
    result.bullets[0].text = rewritten
    raw = "```json\n" + result.model_dump_json() + "\n```"

    applied, parsed = tailor_from_response(raw, document=load_resume())
    assert parsed.bullets[0].text == rewritten
    assert rewritten in applied.render()
    assert "CGPA: 8.00/10" in applied.render()  # locked facts still intact


def test_manual_mode_still_rejects_fabrication():
    """The whole point: removing the API call must not remove the guardrails."""
    document = load_resume()
    result = passthrough_result(document)
    result.bullets[0].text = result.bullets[0].text.replace(r"12\%", r"52\%")
    raw = result.model_dump_json()

    with pytest.raises(ValueError, match="failed validation"):
        tailor_from_response(raw, document=load_resume())
