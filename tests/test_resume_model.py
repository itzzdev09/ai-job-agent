"""
Tests for the LaTeX resume model.

The round-trip test is the load-bearing one: it proves the parser cannot
silently damage the template, so any diff we produce later is exactly and
only the tailoring change we intended.
"""

from agents.resume_model import EditPolicy, Span, load_resume


def test_round_trip_is_byte_identical():
    doc = load_resume()
    assert doc.render() == doc.source


def test_all_expected_sections_are_found():
    doc = load_resume()
    titles = [section.title for section in doc.sections]
    assert titles == [
        "Profile Summary",
        "Education",
        "Experience",
        "Projects",
        "Skills",
        "Certifications \\& Achievements",
    ]


def test_fact_sections_are_locked():
    doc = load_resume()
    assert doc.get_section("Education").policy is EditPolicy.LOCKED
    assert doc.get_section("Certifications \\& Achievements").policy is EditPolicy.LOCKED
    assert not doc.get_section("Education").is_editable


def test_experience_entries_and_bullets_are_located():
    doc = load_resume()
    experience = doc.get_section("Experience")
    assert len(experience.entries) == 2

    first_role, second_role = experience.entries
    assert first_role.locked_fields[0] == "Data Science Intern"
    assert first_role.locked_fields[1] == "Jan 2026 -- Jul 2026"
    assert "Northstar Analytics" in first_role.locked_fields[2]
    assert len(first_role.bullets) == 5
    assert len(second_role.bullets) == 4


def test_project_entries_are_located():
    doc = load_resume()
    projects = doc.get_section("Projects")
    assert len(projects.entries) == 2
    assert projects.entries[0].title == "House Price Prediction System"
    assert projects.entries[1].title == "Explainable Anomaly Detector"
    assert len(projects.entries[0].bullets) == 3


def test_nested_braces_in_bullets_are_parsed_correctly():
    """A bullet containing \\textbf{...} and escaped % must not truncate early."""
    doc = load_resume()
    experience = doc.get_section("Experience")
    first_bullet = experience.entries[0].bullets[0].content
    assert first_bullet.startswith("Assisted in building")
    assert first_bullet.endswith("by \\textbf{12\\%}.")


def test_profile_summary_prose_is_editable():
    doc = load_resume()
    summary = doc.get_section("Profile Summary")
    assert summary.policy is EditPolicy.PROSE_EDITABLE
    assert summary.prose is not None
    assert summary.prose.content.startswith("MCA candidate specializing")


def test_editable_bullets_excludes_locked_sections():
    doc = load_resume()
    # 5 + 4 experience bullets, 3 + 3 project bullets
    assert len(doc.editable_bullets) == 15


def test_staged_edit_changes_only_the_targeted_span():
    doc = load_resume()
    bullet = doc.get_section("Experience").entries[0].bullets[0]
    doc.stage_edit(bullet.span, "Rewritten bullet text.")
    rendered = doc.render()

    assert "Rewritten bullet text." in rendered
    assert "Assisted in building" not in rendered
    # Template, locked facts, and every other bullet survive untouched.
    assert "\\addtolength{\\textwidth}{1.0in}" in rendered
    assert "CGPA: 8.00/10" in rendered
    assert "IBM (90.00\\%)" in rendered
    assert "Cleaned and structured" in rendered
    assert len(rendered.splitlines()) == len(doc.source.splitlines())


def test_find_matching_brace_handles_escapes_and_nesting():
    from agents.resume_model import find_matching_brace

    source = r"\resumeItem{outer \textbf{inner} and \{escaped\} end}tail"
    open_index = source.index("{")
    close_index = find_matching_brace(source, open_index)
    assert source[open_index + 1 : close_index] == r"outer \textbf{inner} and \{escaped\} end"


def test_span_text_extraction():
    doc = load_resume()
    span = Span(0, 20)
    assert span.text(doc.source) == doc.source[:20]


def test_skill_categories_are_parsed():
    doc = load_resume()
    skills = doc.get_section("Skills")
    names = [category.name for category in skills.skills]
    assert names == [
        "Languages",
        "Data Analytics",
        "Machine Learning \\& AI",
        "Data Engineering \\& Tools",
    ]
    assert skills.skills[0].items == ["Python", "SQL", "C++", "Bash"]


def test_skill_reordering_is_applied():
    doc = load_resume()
    languages = doc.get_section("Skills").skills[0]
    doc.reorder_skills(languages, ["SQL", "Python", "Bash", "C++"])
    rendered = doc.render()

    assert "\\textbf{Languages:} SQL, Python, Bash, C++" in rendered
    assert "\\textbf{Data Analytics:} Pandas" in rendered  # other categories untouched
    assert len(rendered.splitlines()) == len(doc.source.splitlines())


def test_skill_reordering_rejects_invented_skills():
    import pytest

    doc = load_resume()
    languages = doc.get_section("Skills").skills[0]
    with pytest.raises(ValueError, match="must be a permutation"):
        doc.reorder_skills(languages, ["Python", "SQL", "C++", "Bash", "Rust"])


def test_skill_reordering_rejects_dropped_skills():
    import pytest

    doc = load_resume()
    languages = doc.get_section("Skills").skills[0]
    with pytest.raises(ValueError, match="must be a permutation"):
        doc.reorder_skills(languages, ["Python", "SQL"])
