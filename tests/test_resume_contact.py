"""
Tests for reading contact details out of the resume, and keeping config on them.

The resume is the source of truth for who the candidate is. These cover the two
ways that breaks: parsing the wrong link out of a header full of hrefs, and
config quietly drifting away from what the resume says.
"""

import dataclasses

import pytest

from agents.resume_contact import ResumeContact, compare, extract_contact, load_contact
from config.settings import get_settings
from scripts.sync_applicant import apply_contact, block_span, set_value

HEADER = r"""
\begin{document}
\begin{center}
    {\Large \bfseries Alex Sample} \\[3pt]
    \small +91 9000012345 $|$ \href{mailto:alex.sample@example.com}{alex.sample@example.com} $|$ \href{https://alexsample.example}{alexsample.example} \\
    \small \href{https://linkedin.com/in/alex-sample}{linkedin.com/in/alex-sample} $|$ \href{https://github.com/alex-sample}{github.com/alex-sample}
\end{center}

\section{Projects}
\href{https://github.com/alex-sample/some-project}{[GitHub]}
\href{https://coursera.org/share/abc}{[Certificate]}
"""


# ---------- parsing ----------

def test_reads_every_detail_from_the_header():
    contact = extract_contact(HEADER)
    assert contact.full_name == "Alex Sample"
    assert contact.email == "alex.sample@example.com"
    assert contact.phone == "+91 9000012345"
    assert contact.linkedin == "https://linkedin.com/in/alex-sample"
    assert contact.github == "https://github.com/alex-sample"
    assert contact.portfolio == "https://alexsample.example"


def test_project_links_further_down_are_not_mistaken_for_the_candidates():
    """The body is full of hrefs; only the header describes the candidate."""
    contact = extract_contact(HEADER)
    assert contact.github == "https://github.com/alex-sample"
    assert "some-project" not in contact.github
    assert "coursera" not in contact.portfolio


def test_latex_separators_are_not_read_as_a_phone_number():
    contact = extract_contact(HEADER)
    assert contact.phone.startswith("+91")
    assert "$" not in contact.phone and "|" not in contact.phone


def test_a_header_without_links_yields_empty_fields_not_guesses():
    tex = r"\begin{center}{\Large \bfseries Jane Doe} \\ \small +91 9876543210\end{center}"
    contact = extract_contact(tex)
    assert contact.full_name == "Jane Doe"
    assert contact.linkedin == ""
    assert contact.github == ""
    assert set(contact.missing()) == {"email", "github", "linkedin", "portfolio"}


def test_the_real_resume_parses():
    """Against the actual main.tex, not a fixture."""
    contact = load_contact()
    assert contact.full_name
    assert "@" in contact.email
    assert contact.phone


# ---------- drift detection ----------

def make_applicant(**overrides):
    base = get_settings().applicant
    return dataclasses.replace(base, **overrides)


def test_matching_config_reports_no_drift():
    contact = ResumeContact(
        full_name="Alex Sample", email="a@b.com", phone="+91 9000012345",
        linkedin="https://linkedin.com/in/alex-sample",
    )
    applicant = make_applicant(
        full_name="Alex Sample", email="a@b.com", phone="+91 9000012345",
        linkedin="https://linkedin.com/in/alex-sample",
    )
    assert compare(contact, applicant) == {}


def test_a_stale_phone_number_is_caught():
    """The failure this exists to prevent: an old number typed into a real form."""
    contact = ResumeContact(phone="+91 9000012345")
    drift = compare(contact, make_applicant(phone="+91 9999999999"))
    assert "phone" in drift
    assert drift["phone"] == ("+91 9000012345", "+91 9999999999")


@pytest.mark.parametrize(
    "resume_value,config_value",
    [
        ("https://linkedin.com/in/alex-sample", "linkedin.com/in/alex-sample"),
        ("+91 9000012345", "+919000012345"),
        ("+91 9000012345", "+91-9000012345"),
    ],
)
def test_formatting_differences_are_not_drift(resume_value, config_value):
    """Same detail written differently is the same detail."""
    contact = ResumeContact(phone=resume_value, linkedin=resume_value)
    applicant = make_applicant(phone=config_value, linkedin=config_value)
    assert compare(contact, applicant) == {}


def test_fields_the_resume_omits_are_never_flagged():
    """Notice period and location are the candidate's to state, not the resume's."""
    contact = ResumeContact(full_name="Alex Sample")  # everything else empty
    drift = compare(contact, make_applicant(full_name="Alex Sample", location="Pune"))
    assert drift == {}


# ---------- config rewriting ----------

CONFIG_SAMPLE = """\
app:
  name: "AI Job Agent"

# A comment that must survive
applicant:
  full_name: ""
  email: ""            # trailing comment
  location: "Pune, India"

email:
  smtp_host: "smtp.gmail.com"
  from_name: ""
"""


def test_block_span_finds_a_top_level_block():
    lines = CONFIG_SAMPLE.splitlines()
    start, end = block_span(lines, "applicant")
    assert lines[start] == "applicant:"
    assert lines[end] == "email:"


def test_block_span_reports_a_missing_block():
    assert block_span(CONFIG_SAMPLE.splitlines(), "nonexistent") == (-1, -1)


def test_set_value_preserves_trailing_comments():
    lines = CONFIG_SAMPLE.splitlines()
    start, end = block_span(lines, "applicant")
    assert set_value(lines, start, end, "email", "a@b.com") is True
    assert lines[start + 2] == '  email: "a@b.com"            # trailing comment'


def test_set_value_reports_no_change_when_already_correct():
    lines = CONFIG_SAMPLE.splitlines()
    start, end = block_span(lines, "applicant")
    set_value(lines, start, end, "email", "a@b.com")
    assert set_value(lines, start, end, "email", "a@b.com") is False


def test_writing_updates_values_and_keeps_everything_else(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG_SAMPLE, encoding="utf-8")

    contact = ResumeContact(
        full_name="Alex Sample", email="alex.sample@example.com",
        phone="+91 9000012345", linkedin="https://linkedin.com/in/alex-sample",
    )
    changed = apply_contact(contact, path)
    written = path.read_text(encoding="utf-8")

    assert 'full_name: "Alex Sample"' in written
    assert 'email: "alex.sample@example.com"' in written
    assert 'from_name: "Alex Sample"' in written        # the sending name too
    assert "# A comment that must survive" in written  # comments intact
    assert 'location: "Pune, India"' in written   # untouched, not in the resume
    assert "applicant.full_name" in changed
    assert "email.from_name" in changed


def test_writing_does_not_invent_keys_the_block_lacks(tmp_path):
    """A key absent from config isn't added silently; only existing ones are set."""
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG_SAMPLE, encoding="utf-8")

    apply_contact(ResumeContact(github="https://github.com/alex-sample"), path)
    assert "github" not in path.read_text(encoding="utf-8")


def test_the_shipped_config_matches_the_shipped_resume():
    """The invariant the user asked for: every detail comes from the resume."""
    assert compare(load_contact(), get_settings().applicant) == {}
