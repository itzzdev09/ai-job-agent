"""
Tests for outreach: draft validation, rate limiting, selection, and sending.

No SMTP and no LLM calls. What's under test is everything that decides whether
a message is fit to send and whether it is allowed to go out right now - the
parts where a bug costs the user their sending reputation or their credibility
with a real recruiter.
"""

from datetime import datetime, timedelta, timezone

import pytest

from agents.outreach_agent import (
    Message,
    OutreachDraft,
    best_job_for,
    load_drafts,
    mark_failed,
    mark_sent,
    pending_contacts,
    remaining_quota,
    seconds_since_last_send,
    send_drafts,
    sent_today,
    store_draft,
    validate_draft,
    wait_for_spacing,
)
from agents.recruiter_agent import Contact, store
from agents.recruiter_linkedin import RecruiterCandidate, store_confirmed
from config.settings import get_settings
from database.db import get_connection, init_db


@pytest.fixture
def settings():
    return get_settings()


def make_contact(**overrides) -> Contact:
    defaults = dict(
        company="Acme", email="careers@acme.com", source="company_site",
        confidence=0.85, name="Priya Nair",
    )
    defaults.update(overrides)
    return Contact(**defaults)


def make_draft(**overrides) -> OutreachDraft:
    defaults = dict(
        subject="Data Analyst role at Acme",
        body=(
            "Hello Priya, I saw Acme is hiring a Data Analyst. I finished my MCA in "
            "Data Science this year and built a churn model in Python and SQL that I "
            "would be glad to walk through. I know I am early in my career, but the "
            "stack in your posting is the one I have been working in. Would you be "
            "open to a short conversation, or should I apply through the site? "
            "Thanks for your time. Jordan"
        ),
        rationale="Led with the stack overlap.",
    )
    defaults.update(overrides)
    return OutreachDraft(**defaults)


def a_contact_id(email: str = "seed@acme.com") -> int:
    """Store a contact and return its row id. outreach.contact_id is a real FK."""
    store([Contact(company="Acme", email=email, source="company_site", confidence=0.7)])
    init_db()
    with get_connection() as conn:
        row = conn.execute("SELECT id FROM contacts WHERE email = ?", (email,)).fetchone()
    return row["id"]


def seed_sent(count: int, when: datetime | None = None) -> None:
    """Put `count` already-sent messages in the audit trail."""
    when = when or datetime.now(timezone.utc)
    contact_id = a_contact_id()
    timestamp = when.isoformat(timespec="seconds")
    with get_connection() as conn:
        for _ in range(count):
            conn.execute(
                """
                INSERT INTO outreach (contact_id, company, channel, body, status,
                                      drafted_at, sent_at)
                VALUES (?, 'Acme', 'email', 'sent body', 'sent', ?, ?)
                """,
                (contact_id, timestamp, timestamp),
            )


# ---------- draft validation ----------

def test_a_good_draft_passes():
    assert validate_draft(make_draft(), "email", make_contact()).ok


@pytest.mark.parametrize(
    "body_fragment",
    ["Hello [Company], I saw your", "Hello {company}, I saw your", "Regards, Your Name"],
)
def test_unfilled_placeholders_are_rejected(body_fragment):
    """A template slot reaching a recruiter's inbox is unrecoverable."""
    draft = make_draft(body=body_fragment + " " + make_draft().body)
    report = validate_draft(draft, "email", make_contact())
    assert not report.ok
    assert any("placeholder" in error for error in report.errors)


@pytest.mark.parametrize(
    "filler",
    [
        "I hope this email finds you well.",
        "To whom it may concern,",
        "Dear Sir/Madam,",
        # The most recognisable AI cold-email opener; a real draft slipped
        # through with it before the check covered these variants.
        "I'm writing to express interest in the Analyst role.",
        "I am writing to express my interest in this position.",
        "I wanted to reach out about your opening.",
    ],
)
def test_mass_mail_filler_is_rejected(filler):
    draft = make_draft(body=filler + " " + make_draft().body)
    report = validate_draft(draft, "email", make_contact())
    assert not report.ok
    assert any("filler" in error for error in report.errors)


def test_a_draft_that_never_names_the_company_is_rejected():
    body = make_draft().body.replace("Acme", "your company")
    report = validate_draft(make_draft(body=body), "email", make_contact())
    assert not report.ok
    assert any("never names the company" in error for error in report.errors)


def test_an_overlong_email_is_rejected():
    body = "Acme " + " ".join(["word"] * 300)
    report = validate_draft(make_draft(body=body), "email", make_contact())
    assert any("too long" in error for error in report.errors)


def test_a_one_line_email_is_rejected():
    report = validate_draft(make_draft(body="Acme, hire me."), "email", make_contact())
    assert any("too thin" in error for error in report.errors)


def test_an_email_without_a_subject_is_rejected():
    report = validate_draft(make_draft(subject=""), "email", make_contact())
    assert any("no subject" in error for error in report.errors)


def test_a_linkedin_note_over_the_character_limit_is_rejected():
    draft = OutreachDraft(subject="", body="Acme " + "x" * 400, rationale="r")
    report = validate_draft(draft, "linkedin", make_contact(channel="linkedin"))
    assert any("over the 280" in error for error in report.errors)


def test_a_short_linkedin_note_passes():
    draft = OutreachDraft(
        subject="",
        body=("Hello Priya, I am a recent MCA Data Science graduate and saw Acme hires "
              "analysts. Would you be open to a quick chat about entry-level openings?"),
        rationale="Short and direct.",
    )
    assert validate_draft(draft, "linkedin", make_contact(channel="linkedin")).ok


def test_a_linkedin_note_with_a_subject_is_rejected():
    draft = OutreachDraft(subject="Hello", body="Acme hi there", rationale="r")
    report = validate_draft(draft, "linkedin", make_contact(channel="linkedin"))
    assert any("no subject line" in error for error in report.errors)


# ---------- rate limiting ----------

def test_sent_today_counts_only_sent_messages():
    seed_sent(3)
    store_draft(Message(contact_id=a_contact_id("other@acme.com"), company="Acme",
                        channel="email", body="draft"))
    assert sent_today() == 3


def test_sent_today_ignores_yesterday(settings):
    seed_sent(2, when=datetime.now(timezone.utc) - timedelta(days=1))
    assert sent_today() == 0


def test_quota_shrinks_as_messages_go_out(settings):
    before = remaining_quota(settings)
    seed_sent(5)
    assert remaining_quota(settings) == before - 5


def test_the_hard_ceiling_caps_the_daily_goal(settings, monkeypatch):
    """
    A goal above the ceiling must not be spendable past the ceiling.

    The campaign ramp is pinned generously here so this exercises the ceiling
    rule alone - the ramp's own limiting is covered in test_campaign.py.
    """
    import dataclasses

    import agents.campaign as campaign

    monkeypatch.setattr(
        campaign, "allowance",
        lambda *a, **k: campaign.Allowance(
            allowed=999, sent_today=0, remaining=999, day_index=9,
            bounce_rate=0.0, halted=False, reason="",
        ),
    )

    scoped = dataclasses.replace(
        settings,
        daily_goals=dataclasses.replace(
            settings.daily_goals, outreach=100, outreach_hard_ceiling=40
        ),
    )
    assert remaining_quota(scoped) == 40


def test_quota_never_goes_negative(settings):
    seed_sent(settings.daily_goals.outreach_hard_ceiling + 10)
    assert remaining_quota(settings) == 0


def test_seconds_since_last_send_is_none_before_anything_is_sent():
    assert seconds_since_last_send() is None


def test_spacing_waits_when_a_send_was_too_recent(settings):
    seed_sent(1, when=datetime.now(timezone.utc) - timedelta(seconds=10))
    slept: list[float] = []
    wait_for_spacing(settings, sleeper=slept.append)

    assert slept, "should have waited"
    assert slept[0] == pytest.approx(settings.daily_goals.min_seconds_between_emails - 10, abs=3)


def test_spacing_does_not_wait_when_the_last_send_is_old(settings):
    seed_sent(1, when=datetime.now(timezone.utc) - timedelta(hours=2))
    slept: list[float] = []
    wait_for_spacing(settings, sleeper=slept.append)
    assert slept == []


# ---------- choosing recipients ----------

def test_unverified_guesses_are_never_drafted_to():
    """Pattern guesses exist to be checked by a human, not mailed."""
    store([Contact(company="Acme", email="careers@acme.com", source="pattern", confidence=0.4)])
    assert pending_contacts() == []


def test_verified_contacts_are_selected_best_first():
    """
    Distinct domains on purpose: the canary gate releases only one address per
    unproven domain, so putting both at acme.com would test the gate rather
    than the ordering this is about.
    """
    store([
        Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.6),
        Contact(company="Beta", email="priya@beta.com", source="job_description", confidence=0.95),
    ])
    contacts = [contact for _, contact in pending_contacts()]
    assert [c.email for c in contacts] == ["priya@beta.com", "hr@acme.com"]


def test_only_one_address_per_unproven_domain_is_offered():
    """
    The canary gate. Four contacts at one employer under a guessed pattern is
    four bounces from one mistake, so the first send settles it for the rest.
    """
    store([
        Contact(company="Acme", email=f"person{i}@acme.com",
                source="company_site", confidence=0.7)
        for i in range(4)
    ])
    assert len(pending_contacts()) == 1


def test_a_risky_address_waits_for_a_human():
    """
    `careers@` is two-for-two on bouncing in this campaign, so it is scored
    above the hold threshold and kept out of the queue until asked for.
    """
    from agents.list_hygiene import score

    store([Contact(company="Acme", email="careers@acme.com",
                   source="company_site", confidence=0.9)])
    with get_connection() as conn:
        conn.execute("UPDATE contacts SET risk_score = ?",
                     (score("careers@acme.com", "company_site").score,))

    assert pending_contacts() == []
    assert len(pending_contacts(include_risky=True)) == 1


def test_a_retired_address_is_never_offered_again():
    from agents.list_hygiene import retire

    store([Contact(company="Acme", email="gone@acme.com",
                   source="company_site", confidence=0.9)])
    contact_id, _ = pending_contacts()[0]
    with get_connection() as conn:
        retire(conn, contact_id, "hard bounce: 550 does not exist", "no_mailbox")

    assert pending_contacts() == []
    assert pending_contacts(include_risky=True) == [], "not even on request"


def test_an_unscored_contact_is_still_reachable():
    """
    A null risk score means 'never checked', which is not evidence of risk. A
    contact discovered since the last sweep must not be silently unreachable.
    """
    store([Contact(company="Acme", email="new.person@acme.com",
                   source="company_site", confidence=0.7)])
    with get_connection() as conn:
        assert conn.execute("SELECT risk_score FROM contacts").fetchone()["risk_score"] is None
    assert len(pending_contacts()) == 1


def test_a_contact_already_written_to_is_not_drafted_again():
    store([Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.6)])
    contact_id, _ = pending_contacts()[0]
    store_draft(Message(contact_id=contact_id, company="Acme", channel="email", body="hi"))
    assert pending_contacts() == []


def test_linkedin_contacts_are_selectable_too():
    store_confirmed(RecruiterCandidate(
        name="Priya Nair", headline="Technical Recruiter at Acme",
        profile_url="https://www.linkedin.com/in/priya", company="Acme",
    ))
    contacts = [contact for _, contact in pending_contacts()]
    assert [c.channel for c in contacts] == ["linkedin"]


def test_best_job_for_picks_the_strongest_posting():
    init_db()
    with get_connection() as conn:
        for score, title in [(0.4, "Weak match"), (0.9, "Data Analyst")]:
            conn.execute(
                """
                INSERT INTO jobs (source, external_id, title, company, url,
                                  relevance_score, discovered_at)
                VALUES ('greenhouse', ?, ?, 'Acme', 'https://x', ?, '2026-08-07T00:00:00+00:00')
                """,
                (title, title, score),
            )
    assert best_job_for("Acme")["title"] == "Data Analyst"


def test_best_job_for_returns_none_when_there_is_no_posting():
    assert best_job_for("Nobody Inc") is None


# ---------- sending ----------

def test_linkedin_drafts_are_never_transmitted(settings, monkeypatch, capsys):
    """Automating LinkedIn DMs risks the account the whole pipeline depends on."""
    store_confirmed(RecruiterCandidate(
        name="Priya Nair", headline="Recruiter at Acme",
        profile_url="https://www.linkedin.com/in/priya", company="Acme",
    ))
    contact_id, _ = pending_contacts()[0]
    store_draft(Message(contact_id=contact_id, company="Acme", channel="linkedin",
                        body="Hello Priya, quick question about Acme openings."))

    def explode(*args, **kwargs):
        raise AssertionError("LinkedIn message must not be sent programmatically")

    monkeypatch.setattr("agents.outreach_agent.send_email", explode)
    assert send_drafts("Acme", settings, assume_yes=True) == 0
    assert "send it yourself" in capsys.readouterr().out


def test_declining_a_draft_leaves_it_unsent(settings, monkeypatch):
    store([Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.6)])
    contact_id, _ = pending_contacts()[0]
    store_draft(Message(contact_id=contact_id, company="Acme", channel="email",
                        subject="Hello", body="Acme body"))

    monkeypatch.setattr("builtins.input", lambda *_: "n")
    monkeypatch.setattr("agents.outreach_agent.send_email",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not send")))

    assert send_drafts("Acme", settings) == 0
    assert len(load_drafts("Acme")) == 1  # still pending


def test_a_send_failure_is_recorded_and_does_not_stop_the_run(settings, monkeypatch):
    # Separate domains so the canary gate offers both - this is about carrying
    # on after a send fails, not about one-address-per-domain.
    store([
        Contact(company="Acme", email="one@acme.com", source="company_site", confidence=0.7),
        Contact(company="Acme", email="two@beta.com", source="company_site", confidence=0.6),
    ])
    for contact_id, _ in pending_contacts():
        store_draft(Message(contact_id=contact_id, company="Acme", channel="email",
                            subject="Hello", body="Acme body"))

    attempts: list[str] = []

    def flaky(message, _settings, account="primary"):
        attempts.append(message["To"])
        if len(attempts) == 1:
            raise RuntimeError("mailbox full")

    monkeypatch.setattr("agents.outreach_agent.send_email", flaky)
    sent = send_drafts("Acme", settings, assume_yes=True, sleeper=lambda _: None)

    assert sent == 1
    assert len(attempts) == 2  # carried on after the failure
    with get_connection() as conn:
        statuses = {row["status"] for row in conn.execute("SELECT status FROM outreach")}
    assert statuses == {"sent", "failed"}


def test_a_permanent_send_failure_retires_the_contact_and_flags_siblings(settings, monkeypatch):
    """
    Regression for a real gap found on 11 Aug 2026: a batch send hit a 40%
    synchronous-rejection rate from Gmail's relay, and every one of those
    failures only called mark_failed - the contact stayed verified and
    redraftable, and its domain siblings learned nothing. A permanent
    send-time failure now has to be handled exactly like a bounce
    inbox_agent reads later: the contact is retired and its domain's other
    live contacts are flagged.
    """
    from datetime import datetime, timezone

    store([
        Contact(company="Acme", email="one@acme.com", source="compiled_list", confidence=0.35),
        Contact(company="Acme", email="two@acme.com", source="compiled_list", confidence=0.35),
    ])
    # compiled_list needs a passing verification ping before pending_contacts
    # will offer it - give both one, as send_verification_pings would.
    init_db()
    with get_connection() as conn:
        for email in ("one@acme.com", "two@acme.com"):
            contact_id = conn.execute(
                "SELECT id FROM contacts WHERE email = ?", (email,)
            ).fetchone()["id"]
            conn.execute(
                """
                INSERT INTO outreach (contact_id, company, channel, subject, body,
                                      status, drafted_at, sent_at, sender, kind)
                VALUES (?, 'Acme', 'email', 'Quick check', 'hi', 'sent', ?, ?,
                        'secondary', 'verification')
                """,
                (contact_id, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )

    # Only one of the two is released by the canary gate; draft only that one,
    # exactly as draft_all would - drafting the held one too would defeat the
    # point of the test (both would end up in `outreach`, not just the sender).
    pending = pending_contacts()
    assert len(pending) == 1
    contact_id, sent_contact = pending[0]
    store_draft(Message(contact_id=contact_id, company="Acme", channel="email",
                        subject="Hello", body="Acme body"))
    held_email = "two@acme.com" if sent_contact.email == "one@acme.com" else "one@acme.com"

    def rejected(message, _settings, account="primary"):
        raise RuntimeError("550 The email account that you tried to reach does not exist.")

    monkeypatch.setattr("agents.outreach_agent.send_email", rejected)
    send_drafts("Acme", settings, assume_yes=True, sleeper=lambda _: None)

    with get_connection() as conn:
        sender_row = conn.execute(
            "SELECT verified, retired_reason FROM contacts WHERE email = ?",
            (sent_contact.email,),
        ).fetchone()
        held_row = conn.execute(
            "SELECT risk_score FROM contacts WHERE email = ?", (held_email,)
        ).fetchone()

    assert sender_row["verified"] == 0
    assert "hard bounce" in sender_row["retired_reason"]
    assert held_row["risk_score"] and held_row["risk_score"] >= 0.5


def test_a_transient_send_failure_does_not_retire_anything(settings, monkeypatch):
    """A full mailbox or a timeout is not evidence the address is dead."""
    store([Contact(company="Acme", email="busy@acme.com", source="company_site", confidence=0.7)])
    for contact_id, _ in pending_contacts():
        store_draft(Message(contact_id=contact_id, company="Acme", channel="email",
                            subject="Hello", body="Acme body"))

    monkeypatch.setattr(
        "agents.outreach_agent.send_email",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mailbox full, try again later")),
    )
    send_drafts("Acme", settings, assume_yes=True, sleeper=lambda _: None)

    with get_connection() as conn:
        row = conn.execute(
            "SELECT verified, retired_reason FROM contacts WHERE email = 'busy@acme.com'"
        ).fetchone()
    assert row["verified"] == 1
    assert row["retired_reason"] is None


def test_sending_stops_at_the_daily_quota(settings, monkeypatch):
    import dataclasses

    scoped = dataclasses.replace(
        settings,
        daily_goals=dataclasses.replace(settings.daily_goals, outreach=2, outreach_hard_ceiling=2),
    )
    # One domain each, so all four reach the queue and the quota is what stops
    # the run rather than the canary gate.
    store([
        Contact(company="Acme", email=f"c{i}@acme{i}.com", source="company_site", confidence=0.7)
        for i in range(4)
    ])
    for contact_id, _ in pending_contacts():
        store_draft(Message(contact_id=contact_id, company="Acme", channel="email",
                            subject="Hello", body="Acme body"))

    monkeypatch.setattr("agents.outreach_agent.send_email", lambda *a, **k: None)
    assert send_drafts("Acme", scoped, assume_yes=True, sleeper=lambda _: None) == 2


def test_nothing_sends_once_the_quota_is_spent(settings, monkeypatch):
    seed_sent(settings.daily_goals.outreach_hard_ceiling)
    monkeypatch.setattr("agents.outreach_agent.send_email",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("over quota")))
    assert send_drafts(None, settings, assume_yes=True) == 0


def test_mark_sent_and_mark_failed_move_a_draft_out_of_pending():
    contact_id = a_contact_id()
    draft_id = store_draft(Message(contact_id=contact_id, company="Acme",
                                   channel="email", body="b"))
    mark_sent(draft_id)
    assert load_drafts("Acme") == []

    other = store_draft(Message(contact_id=contact_id, company="Acme",
                                channel="email", body="b2"))
    mark_failed(other, "smtp said no")
    assert load_drafts("Acme") == []


class TestCompanyClaimGrounding:
    """
    A model asked to sound knowledgeable about a company will invent a funding
    round, and that lands in the inbox of someone who knows it did not happen.
    Any sentence telling the employer about themselves must trace to their site.
    """

    def _contact(self):
        from agents.recruiter_agent import Contact

        return Contact(
            company="Acme", email="priya@acme.com", source="company_site",
            name="Priya Menon", title="Head HR", confidence=0.8,
        )

    def _finding(self):
        from agents.company_research import Finding

        return Finding(
            company="Acme", url="https://acme.test",
            sentences=(
                "We build supply chain software for mid-market manufacturers.",
                "Our platform serves over 300 customers across India.",
            ),
        )

    def _draft(self, body):
        from agents.outreach_agent import OutreachDraft

        return OutreachDraft(subject="Acme roles", body=body, rationale="x")

    def test_grounded_claim_passes(self):
        from agents.outreach_agent import validate_draft

        body = (
            "Hello Priya, I saw that Acme builds supply chain software for "
            "manufacturers, and your platform serves customers across India. "
            "I have spent two internships cleaning and modelling logistics data "
            "in Python and SQL, which is the same kind of work behind those "
            "numbers. I would value the chance to be considered for analyst openings."
        )
        assert validate_draft(self._draft(body), "email", self._contact(), self._finding()).ok

    def test_invented_claim_is_rejected(self):
        from agents.outreach_agent import validate_draft

        body = (
            "Hello Priya, congratulations on Acme's recent Series C funding round "
            "and your expansion into fintech lending across Europe last quarter. "
            "I have spent two internships cleaning and modelling data in Python "
            "and SQL, and would value the chance to be considered for analyst "
            "openings at your organisation this year."
        )
        report = validate_draft(self._draft(body), "email", self._contact(), self._finding())
        assert not report.ok
        assert any("unsupported claim" in e for e in report.errors)

    def test_no_finding_means_no_grounding_check(self):
        """An unreadable site must not block the message, only the claims."""
        from agents.outreach_agent import validate_draft

        body = (
            "Hello Priya, I am an MCA Data Science candidate with two internships "
            "in Python and SQL analytics work, and I am interested in analyst "
            "openings at Acme. I would value the chance to share my resume with "
            "you and hear whether anything suitable is open at the moment."
        )
        assert validate_draft(self._draft(body), "email", self._contact(), None).ok


class TestClaimDetectionPrecision:
    """
    The first version of this triggered on the word "your" and rejected every
    draft ever written - "My resume is attached for your review" was read as a
    factual claim about the employer. These pin the real sentences that broke it.
    """

    def _is_claim(self, sentence, company="Acme"):
        from agents.outreach_agent import _claims_about_company

        return _claims_about_company(sentence, company)

    def test_courtesies_are_not_company_claims(self):
        for sentence in (
            "My resume is attached for your review and consideration today.",
            "I would value the chance to hear about your openings this quarter.",
            "Thank you for your time reading this message, I appreciate it.",
            "I came across your post for the Python Developer role last week.",
        ):
            assert not self._is_claim(sentence), sentence

    def test_candidate_statements_are_not_company_claims(self):
        sentence = ("My background is data science, not telecom engineering, so I "
                    "want to be upfront that I do not have that experience.")
        assert not self._is_claim(sentence)

    def test_real_business_claims_are_detected(self):
        for sentence in (
            "Acme builds supply chain software for mid-market manufacturers today.",
            "Congratulations on your recent funding round and expansion into Europe.",
            "Your platform serves more than 300 customers across the region.",
        ):
            assert self._is_claim(sentence), sentence

    def test_short_fragments_are_ignored(self):
        assert not self._is_claim("Acme builds things.")


class TestAttachmentPromise:
    """
    Six messages went out saying "my resume is attached" with no resume on
    them, because draft_all never set resume_pdf. The body promising an
    attachment must be enough to guarantee one, or to stop the send.
    """

    def test_detects_the_common_phrasings(self):
        from agents.outreach_agent import promises_an_attachment

        for body in (
            "My resume is attached for your review.",
            "I have attached my resume below.",
            "Attaching my resume for reference.",
            "Please find my resume enclosed and attached for your review.",
        ):
            assert promises_an_attachment(body), body

    def test_ignores_a_message_that_promises_nothing(self):
        from agents.outreach_agent import promises_an_attachment

        assert not promises_an_attachment(
            "Happy to send my resume if that would be useful to you."
        )

    def test_resume_attachment_finds_the_compiled_pdf(self, tmp_path):
        from agents.outreach_agent import resume_attachment
        from config.settings import get_settings

        import dataclasses

        (tmp_path / "main.pdf").write_bytes(b"%PDF-1.4")
        base = get_settings()
        paths = dataclasses.replace(
            base.paths, downloads=tmp_path / "none", resume_source=tmp_path / "main.tex")
        found = resume_attachment(dataclasses.replace(base, paths=paths))
        assert found is not None and found.exists(), "no resume file available to attach"
        assert found.suffix == ".pdf"

    def test_respects_the_attach_resume_setting(self):
        import dataclasses

        from agents.outreach_agent import resume_attachment
        from config.settings import get_settings

        settings = get_settings()
        off = dataclasses.replace(settings, email=dataclasses.replace(
            settings.email, attach_resume=False))
        assert resume_attachment(off) is None
