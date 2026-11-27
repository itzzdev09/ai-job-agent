"""
Tests for backend selection, reply parsing, and batch manual drafting.

No model is ever called. What matters here is that the machine picks the right
backend, that a hand-pasted reply survives every shape a copy-paste produces,
and that a manually drafted message faces exactly the same validation as an
API-generated one.
"""

import dataclasses

import pytest
from pydantic import BaseModel

from agents.llm import (
    LLMUnavailable,
    available_backend,
    build_prompt,
    complete,
    describe_backend,
    extract_json,
    parse_into,
)
from config.settings import get_settings


class Sample(BaseModel):
    name: str
    count: int = 0


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def no_cli(monkeypatch):
    monkeypatch.setattr("agents.llm.find_claude_cli", lambda: None)


@pytest.fixture
def with_cli(monkeypatch, tmp_path):
    fake = tmp_path / "claude.cmd"
    fake.write_text("echo")
    monkeypatch.setattr("agents.llm.find_claude_cli", lambda: fake)
    return fake


def keyed(settings, key="sk-ant-test"):
    return dataclasses.replace(settings, anthropic_api_key=key)


def backend(settings, name):
    return dataclasses.replace(settings, llm=dataclasses.replace(settings.llm, backend=name))


# ---------- backend selection ----------

def test_auto_prefers_the_cli_over_a_paid_api_key(settings, with_cli):
    """The CLI runs on a Pro subscription; the API bills per call."""
    assert available_backend(keyed(settings)) == "cli"


def test_auto_falls_back_to_the_api_key(settings, no_cli):
    assert available_backend(keyed(settings)) == "api"


def test_auto_reports_none_with_neither(settings, no_cli):
    assert available_backend(dataclasses.replace(settings, anthropic_api_key="")) == "none"


def test_forcing_the_cli_when_it_is_missing_reports_none(settings, no_cli):
    assert available_backend(backend(keyed(settings), "cli")) == "none"


def test_forcing_the_api_ignores_an_available_cli(settings, with_cli):
    assert available_backend(backend(keyed(settings), "api")) == "api"


def test_manual_backend_never_calls_out(settings, with_cli):
    assert available_backend(backend(keyed(settings), "manual")) == "none"


def test_no_backend_raises_with_the_prompt_attached(settings, no_cli):
    bare = dataclasses.replace(settings, anthropic_api_key="")
    with pytest.raises(LLMUnavailable) as caught:
        complete("SYSTEM RULES", "USER CONTENT", Sample, bare)

    # The prompt must be complete enough to paste straight into Claude.
    assert "SYSTEM RULES" in caught.value.prompt
    assert "USER CONTENT" in caught.value.prompt
    assert "count" in caught.value.prompt  # the schema is included


def test_describe_backend_explains_the_options_when_there_are_none(settings, no_cli):
    described = describe_backend(dataclasses.replace(settings, anthropic_api_key=""))
    assert "claude-code" in described  # points at the free-with-Pro route
    assert "ANTHROPIC_API_KEY" in described


# ---------- reply parsing ----------

@pytest.mark.parametrize(
    "raw",
    [
        '{"name": "Acme", "count": 2}',
        '```json\n{"name": "Acme", "count": 2}\n```',
        '```\n{"name": "Acme", "count": 2}\n```',
        'Sure! Here is the JSON:\n{"name": "Acme", "count": 2}\nHope that helps.',
        '\n\n  {"name": "Acme", "count": 2}  \n',
    ],
)
def test_every_shape_a_copy_paste_produces_is_accepted(raw):
    assert parse_into(raw, Sample) == Sample(name="Acme", count=2)


def test_a_json_array_is_extracted_too():
    assert extract_json('```json\n[1, 2, 3]\n```') == [1, 2, 3]


def test_literal_newlines_inside_strings_are_accepted():
    """
    An email body has real line breaks, and the model writes them literally
    rather than as \\n escapes. Strict JSON rejects that, which failed every
    outreach draft that came back through the CLI.
    """
    raw = '{"name": "Acme", "body": "Hello there,\n\nI saw your posting.\n\nThanks"}'
    parsed = extract_json(raw)
    assert parsed["body"].count("\n") == 4
    assert parsed["body"].startswith("Hello there,")


def test_a_realistic_outreach_reply_parses():
    from agents.outreach_agent import BatchResult

    raw = (
        '{"messages": [{"index": 0, "subject": "Analyst role at Acme",\n'
        '"body": "Hello Priya,\n\nI saw Acme is hiring analysts.\n\nThanks,\nJordan",\n'
        '"rationale": "stack overlap"}]}'
    )
    result = parse_into(raw, BatchResult)
    assert result.messages[0].body.startswith("Hello Priya,")
    assert "\n\n" in result.messages[0].body


def test_a_reply_with_no_json_is_rejected():
    with pytest.raises(ValueError, match="No JSON"):
        parse_into("I could not complete that request.", Sample)


def test_malformed_json_is_rejected_with_a_readable_error():
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_into('{"name": "Acme",}', Sample)


def test_a_reply_of_the_wrong_shape_is_rejected():
    with pytest.raises(ValueError, match="did not match"):
        parse_into('{"wrong_field": 1}', Sample)


# ---------- prompt assembly ----------

def test_the_prompt_carries_rules_content_and_schema():
    prompt = build_prompt("THE RULES", "THE CONTENT", Sample)
    assert "THE RULES" in prompt
    assert "THE CONTENT" in prompt
    assert '"name"' in prompt
    assert "JSON only" in prompt


# ---------- batch manual drafting ----------

def test_a_batch_reply_is_validated_exactly_like_an_api_one():
    """Manual mode moves the model call out of the pipeline, not the guardrails."""
    from agents.outreach_agent import ingest_batch, pending_contacts
    from agents.recruiter_agent import Contact, store

    store([Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.7)])
    pending = pending_contacts()

    good_body = (
        "Hello, I saw Acme is hiring analysts. I finished my MCA in Data Science "
        "this year and built a churn model in Python and SQL I would be glad to "
        "walk through. Would you be open to a short conversation about "
        "entry-level openings, or should I apply through the site? Thank you."
    )
    reply = (
        '{"messages": [{"index": 0, "subject": "Analyst role at Acme", "body": '
        f'{good_body!r}'.replace("'", '"') + ', "rationale": "stack overlap"}]}'
    )

    stored, rejected = ingest_batch(reply, pending)
    assert len(stored) == 1
    assert rejected == []


def test_a_batch_message_with_a_placeholder_is_rejected():
    from agents.outreach_agent import ingest_batch, load_drafts, pending_contacts
    from agents.recruiter_agent import Contact, store

    store([Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.7)])
    pending = pending_contacts()

    reply = (
        '{"messages": [{"index": 0, "subject": "Role at Acme", '
        '"body": "Hello [Company], I am writing about your Acme opening and would '
        'love to discuss how my background in Python and SQL fits the team you are '
        'building out this year for the analytics function.", "rationale": "x"}]}'
    )

    stored, rejected = ingest_batch(reply, pending)
    assert stored == []
    assert any("placeholder" in problem for problem in rejected)
    assert load_drafts() == []


def test_an_out_of_range_index_is_reported_not_applied():
    from agents.outreach_agent import ingest_batch, pending_contacts
    from agents.recruiter_agent import Contact, store

    store([Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.7)])
    pending = pending_contacts()

    reply = '{"messages": [{"index": 7, "subject": "s", "body": "b", "rationale": "r"}]}'
    stored, rejected = ingest_batch(reply, pending)

    assert stored == []
    assert any("index 7" in problem for problem in rejected)


def test_the_batch_prompt_numbers_every_contact():
    from agents.outreach_agent import build_batch_message, pending_contacts
    from agents.recruiter_agent import Contact, store

    store([
        Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.7),
        Contact(company="Globex", email="jobs@globex.com", source="company_site", confidence=0.6),
    ])
    message = build_batch_message(pending_contacts(), get_settings())

    assert "## Contact 0" in message
    assert "## Contact 1" in message
    assert "Write 2 messages" in message
