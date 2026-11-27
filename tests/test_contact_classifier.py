"""
Tests for contact classification.

Headlines here are the shapes that actually appear on Indian LinkedIn, because
that's where the old substring matcher failed: it counted job seekers as
recruiters and threw away founders, who are the people who can actually say yes
at a twenty-person startup.
"""

import pytest

from agents.contact_classifier import Classification, classify, rank_contacts


# ---------- the false positive that cost the most ----------

@pytest.mark.parametrize(
    "headline",
    [
        "Aspiring HR Professional | Open to Work",
        "Fresher seeking Talent Acquisition roles",
        "HR Executive | Immediate Joiner | Looking for opportunities",
        "Actively looking for HR Generalist roles",
        "MBA HR | Open to Work | Any leads appreciated",
        "Recruiter | In search of new opportunities",
    ],
)
def test_job_seekers_are_never_contactable(headline):
    """Someone hunting for HR work cannot hire you, however HR their headline reads."""
    result = classify(headline, company="Acme")
    assert result.category == "job_seeker"
    assert result.is_contactable is False


def test_a_disqualifier_beats_a_strong_hiring_title():
    """'Talent Acquisition Manager seeking opportunities' is a candidate, not a hirer."""
    result = classify("Talent Acquisition Manager seeking new opportunities", company="Acme")
    assert result.category == "job_seeker"


@pytest.mark.parametrize(
    "headline",
    ["Ex-Recruiter at Google", "Student at IIT Delhi", "Former HR Manager"],
)
def test_past_roles_and_students_are_not_hiring(headline):
    assert classify(headline).is_contactable is False


# ---------- the target the old version threw away ----------

@pytest.mark.parametrize(
    "headline",
    [
        "Founder & CEO at Acme",
        "Co-Founder at Acme",
        "CTO at Acme | We're hiring",
        "Managing Director, Acme",
        "Head of Engineering at Acme",
    ],
)
def test_startup_decision_makers_are_high_priority(headline):
    """At a 20-person startup the founder is the hiring manager."""
    result = classify(headline, company="Acme")
    assert result.category == "decision_maker"
    assert result.is_contactable is True
    assert result.priority == 0


def test_decision_makers_outrank_recruiters():
    founder = classify("Founder at Acme", company="Acme")
    recruiter = classify("Technical Recruiter at Acme", company="Acme")
    assert founder.priority < recruiter.priority


# ---------- in-house hiring staff ----------

@pytest.mark.parametrize(
    "headline",
    [
        "Talent Acquisition Specialist at Acme",
        "Technical Recruiter",
        "HR Business Partner at Acme",
        "People Operations Lead",
        "Campus Recruitment - Acme",
        "Hiring Manager, Data Team",
    ],
)
def test_hiring_staff_are_contactable(headline):
    result = classify(headline, company="Acme")
    assert result.category == "hiring_staff"
    assert result.is_contactable is True


def test_a_weak_hr_hint_alone_is_not_enough():
    """'People & Culture enthusiast' shouldn't burn a send."""
    result = classify("People and culture enthusiast")
    assert result.is_contactable is False


def test_saying_they_are_hiring_lifts_a_weak_signal():
    quiet = classify("HR at Acme", company="Acme")
    loud = classify("HR at Acme | We are hiring", company="Acme")
    assert loud.score > quiet.score
    assert loud.is_contactable is True


# ---------- agencies ----------

@pytest.mark.parametrize(
    "headline",
    [
        "Recruiter at TalentBridge Staffing Solutions",
        "Senior Consultant at ABC Recruitment Agency",
        "Hiring Partner | Manpower Services",
    ],
)
def test_agency_recruiters_are_separated_from_in_house(headline):
    result = classify(headline)
    assert result.category == "agency_recruiter"
    assert result.is_contactable is True  # useful, just not first


def test_agencies_rank_below_in_house_staff():
    agency = classify("Recruiter at ABC Staffing Solutions")
    in_house = classify("Technical Recruiter at Acme", company="Acme")
    assert in_house.priority < agency.priority


# ---------- unrelated ----------

@pytest.mark.parametrize(
    "headline",
    ["Software Engineer at Acme", "Product Manager", "Data Scientist | Python, SQL", ""],
)
def test_unrelated_profiles_are_not_contactable(headline):
    assert classify(headline, company="Acme").is_contactable is False


# ---------- corroboration ----------

def test_naming_the_target_company_raises_confidence():
    at_company = classify("Technical Recruiter at Acme", company="Acme")
    elsewhere = classify("Technical Recruiter at Globex", company="Acme")
    assert at_company.score > elsewhere.score
    assert at_company.at_target_company is True
    assert elsewhere.at_target_company is False


def test_company_match_alone_does_not_qualify_anyone():
    """Working at the target company isn't a reason to mail someone."""
    assert classify("Software Engineer at Acme", company="Acme").is_contactable is False


def test_punctuation_styles_do_not_change_the_verdict():
    for headline in ["Co-Founder & CEO, Acme", "Co Founder and CEO | Acme", "co-founder/CEO Acme"]:
        assert classify(headline, company="Acme").category == "decision_maker"


# ---------- explanation and ranking ----------

def test_classification_explains_itself():
    explanation = classify("Talent Acquisition at Acme", company="Acme").explain()
    assert "hiring_staff" in explanation
    assert "talent acquisition" in explanation


def test_rank_contacts_orders_and_filters():
    pairs = [
        ("seeker", classify("Aspiring HR | Open to work")),
        ("agency", classify("Recruiter at ABC Staffing Solutions")),
        ("founder", classify("Founder at Acme", company="Acme")),
        ("recruiter", classify("Technical Recruiter at Acme", company="Acme")),
        ("engineer", classify("Software Engineer at Acme", company="Acme")),
    ]
    ranked = [name for name, _ in rank_contacts(pairs)]
    assert ranked == ["founder", "recruiter", "agency"]


def test_rank_contacts_on_an_empty_list():
    assert rank_contacts([]) == []


class TestNameEmailCorroboration:
    """
    Hiring posts are often reposted by aggregator accounts, so the post author
    and the address published inside it are different people. Greeting a
    recruiter by a stranger's name is worse than a neutral opening.
    """

    def test_reposter_name_is_rejected(self):
        from agents.outreach_agent import name_matches_email

        assert not name_matches_email("SkillUp Training", "rohan.mehta2@bigco-demo.com")

    def test_matching_name_is_accepted(self):
        from agents.outreach_agent import name_matches_email

        assert name_matches_email("Rohan Mehta", "rohan.mehta2@bigco-demo.com")
        assert name_matches_email("Priya Menon", "priya@company.io")

    def test_generic_alias_gets_no_name(self):
        from agents.outreach_agent import name_matches_email

        assert not name_matches_email("Talent Team", "careers@stripe.com")

    def test_blank_inputs_are_safe(self):
        from agents.outreach_agent import name_matches_email

        assert not name_matches_email("", "a@b.com")
        assert not name_matches_email("Someone", "")
        assert not name_matches_email("Someone", "not-an-email")


class TestMailboxRank:
    """
    Ranking policy, rewritten after real delivery reports came back.

    `careers@stripe.com` bounced with "address not found" and `hr@gadgetco-demo.com`
    failed the same way: large employers route hiring through an ATS and never
    create the mailbox everyone assumes exists. So a named human now outranks a
    role alias, which is the reverse of what this file asserted before.
    """

    def test_person_who_published_in_a_hiring_post_ranks_highest(self):
        from agents.outreach_agent import mailbox_rank

        assert mailbox_rank("rohan.mehta2@bigco-demo.com", "social_post") == 4

    def test_named_individual_now_beats_a_role_alias(self):
        from agents.outreach_agent import mailbox_rank

        person = mailbox_rank("claire.dubois@chemco-demo.com", "company_site")
        alias = mailbox_rank("askhr-apac@chemco-demo.com", "company_site")
        assert person > alias, "role aliases bounce; a named human reads their inbox"

    def test_careers_alias_is_demoted_not_excluded(self):
        """It bounced once, but a small company's careers@ is often real."""
        from agents.outreach_agent import mailbox_rank

        assert mailbox_rank("careers@stripe.com", "company_site") == 1

    def test_support_and_press_mailboxes_are_excluded(self):
        from agents.outreach_agent import mailbox_rank

        for address in ("support@groww.in", "info@rebootco-demo.com",
                        "inquiry@cognizant.com", "press@corp.com"):
            assert mailbox_rank(address, "company_site") == 0

    def test_malformed_address_ranks_below_everything(self):
        from agents.outreach_agent import mailbox_rank

        assert mailbox_rank("not-an-email", "company_site") == -1

    def test_role_alias_is_not_mistaken_for_a_person(self):
        from agents.outreach_agent import looks_like_a_person

        for alias in ("careers", "hr", "askhr-apac", "recruiting", "talent"):
            assert not looks_like_a_person(alias)

    def test_person_shaped_locals_are_recognised(self):
        from agents.outreach_agent import looks_like_a_person

        for local in ("rohan.mehta2", "claire.dubois", "nehakapoor"):
            assert looks_like_a_person(local)


class TestGreetingName:
    """
    Indian directories often list people surname-first and in capitals, so the
    first token is frequently the surname. A draft opened "Hi KONDAPALLI,"
    reads as a mail merge; the address settles which name they go by.
    """

    def test_picks_the_name_that_matches_the_address(self):
        from agents.outreach_agent import greeting_name

        assert greeting_name("KONDAPALLI MEENA", "meena.d@hsn-demo.com") == "Meena"

    def test_handles_western_order_too(self):
        from agents.outreach_agent import greeting_name

        assert greeting_name("Priya Menon", "priya@acme.com") == "Priya"

    def test_falls_back_to_the_first_token(self):
        from agents.outreach_agent import greeting_name

        assert greeting_name("Rahul Verma", "info@acme.com") == "Rahul"

    def test_normalises_shouting(self):
        from agents.outreach_agent import greeting_name

        assert greeting_name("HARINI T", "harini.t@staffco-demo.com") == "Harini"

    def test_empty_name_is_safe(self):
        from agents.outreach_agent import greeting_name

        assert greeting_name("", "a@b.com") == ""


class TestPersonalMailboxRanking:
    """
    A compiled directory mixes work addresses with people's own gmail accounts.
    Personal inboxes filter unsolicited mail hardest and go stale fastest, so a
    work address for a named person should always be tried first.
    """

    def test_work_address_outranks_personal(self):
        from agents.outreach_agent import mailbox_rank

        work = mailbox_rank("sneha.rao@cloudco-demo.com", "compiled_list")
        personal = mailbox_rank("sam.demo@gmail.com", "compiled_list")
        assert work > personal

    def test_personal_still_beats_a_role_alias(self):
        from agents.outreach_agent import mailbox_rank

        personal = mailbox_rank("sam.demo@gmail.com", "compiled_list")
        alias = mailbox_rank("careers@acme.com", "company_site")
        assert personal > alias

    def test_hiring_post_address_still_ranks_top(self):
        from agents.outreach_agent import mailbox_rank

        assert mailbox_rank("rohan.mehta2@bigco-demo.com", "social_post") == 4


class TestCompanyNaming:
    """
    The stored company is often domain-derived ("Northwindgroup") or scanned with
    a city attached ("NORTHWIND FINANCIAL Gurgaon"), while a person writes
    "Northwind Group" and "Northwind". An exact substring test rejected a run of
    perfectly good drafts.
    """

    def test_accepts_spaced_form_of_a_squashed_name(self):
        from agents.outreach_agent import names_the_company

        assert names_the_company("I admire what Northwind Group builds.", "Northwindgroup")

    def test_ignores_a_trailing_city(self):
        from agents.outreach_agent import names_the_company

        assert names_the_company(
            "I am writing about openings at Northwind.", "NORTHWIND FINANCIAL Gurgaon"
        )

    def test_ignores_legal_suffixes(self):
        from agents.outreach_agent import names_the_company

        assert names_the_company(
            "OM Logistics moves freight nationwide.", "OM LOGISTICS LTD"
        )

    def test_still_catches_a_message_that_names_nobody(self):
        from agents.outreach_agent import names_the_company

        assert not names_the_company(
            "I am interested in any openings you may have.", "Northwindgroup"
        )


class TestSharedOpsMailboxes:
    def test_ops_rota_is_not_a_person(self):
        from agents.outreach_agent import mailbox_rank

        assert mailbox_rank("pune_ops@freightco-demo.co.in", "compiled_list") == 0
