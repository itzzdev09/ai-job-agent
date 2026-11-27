"""
Tests for hiring-contact discovery: extraction, ranking, domain resolution, storage.

No live HTTP: pages are served from a fake fetcher so the suite stays fast and
deterministic, and so the no-personal-address-guessing rule can be asserted
rather than assumed.
"""

import dataclasses

import pytest

from agents.recruiter_agent import (
    Contact,
    ResolvedDomain,
    company_slug,
    contacts_from_company_site,
    contacts_from_job_descriptions,
    discover,
    domain_candidates,
    extract_emails,
    extract_named_contacts,
    is_person_shaped,
    is_usable_email,
    load_contacts,
    looks_like_person_name,
    page_mentions_company,
    pattern_contacts,
    rank,
    resolve_domain,
    score_contact,
    store,
)
from config.settings import get_settings
from database.db import get_connection, init_db


class FakeFetcher:
    """Serves canned HTML by URL; anything unlisted is unreachable."""

    def __init__(self, pages: dict[str, str], settings=None, disallowed: set[str] | None = None):
        self.pages = pages
        self.settings = settings or get_settings()
        self.disallowed = disallowed or set()
        self.requested: list[str] = []

    def allowed(self, url: str) -> bool:
        return url not in self.disallowed

    def get(self, url: str, timeout: int | None = None) -> str | None:
        if not self.allowed(url):
            return None
        self.requested.append(url)
        return self.pages.get(url)


@pytest.fixture
def settings():
    return get_settings()


def insert_job(**overrides) -> int:
    defaults = dict(
        source="greenhouse", external_id="1", title="Data Analyst", company="Acme",
        location="Hyderabad", remote_type="", url="https://boards.example/1",
        description="Send your CV to careers@acme.com", salary_range="",
        relevance_score=0.8, discovered_at="2026-08-07T00:00:00+00:00",
    )
    defaults.update(overrides)
    init_db()
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO jobs (source, external_id, title, company, location, remote_type,
                              url, description, salary_range, relevance_score, discovered_at)
            VALUES (:source, :external_id, :title, :company, :location, :remote_type,
                    :url, :description, :salary_range, :relevance_score, :discovered_at)
            """,
            defaults,
        )
        return cursor.lastrowid


# ---------- address filtering ----------

@pytest.mark.parametrize(
    "email,expected",
    [
        ("careers@acme.com", True),
        ("priya.nair@acme.co.in", True),
        ("noreply@acme.com", False),
        ("no-reply@acme.com", False),
        ("hr@example.com", False),          # placeholder domain
        ("careers@yourcompany.com", False),
        ("logo@2x.png", False),             # retina asset filename
        ("hero@3x.jpg", False),
        ("not-an-email", False),
        ("two@at@signs.com", False),
        ("name@acme.com", False),           # template placeholder local part
    ],
)
def test_is_usable_email(email, expected):
    assert is_usable_email(email) is expected


# ---------- extraction ----------

def test_extract_emails_puts_mailto_links_first():
    html = """
        <p>Questions about our product? write to sales@acme.com</p>
        <a href="mailto:careers@acme.com?subject=Application">Careers</a>
    """
    assert extract_emails(html) == ["careers@acme.com", "sales@acme.com"]


def test_extract_emails_deduplicates_and_lowercases():
    html = '<a href="mailto:HR@Acme.com">HR</a> or mail hr@acme.com again'
    assert extract_emails(html) == ["hr@acme.com"]


def test_extract_emails_drops_junk_and_assets():
    html = 'noreply@acme.com you@example.com logo@2x.png careers@acme.com'
    assert extract_emails(html) == ["careers@acme.com"]


def test_extract_emails_handles_page_without_addresses():
    assert extract_emails("<html><body>No contact here</body></html>") == []


def test_extract_named_contacts_records_published_names():
    html = '<a href="mailto:priya@acme.com">Priya Nair</a>'
    assert extract_named_contacts(html) == {"priya@acme.com": "Priya Nair"}


def test_extract_named_contacts_ignores_label_anchors():
    html = '<a href="mailto:careers@acme.com">Email us</a>'
    assert extract_named_contacts(html) == {}


@pytest.mark.parametrize(
    "email,expected",
    [
        ("jane.diaz@stripe.com", True),
        ("priya_nair@acme.com", True),
        ("careers@acme.com", False),
        ("hr.india@acme.com", False),        # a function, not a person
        ("campus.hiring@acme.com", False),
        ("talent.acquisition@acme.com", False),
        ("support2@acme.com", False),        # single token
    ],
)
def test_is_person_shaped(email, expected):
    assert is_person_shaped(email) is expected


def test_website_body_text_drops_sample_personal_addresses():
    """Stripe's docs publish jane.diaz@stripe.com as an example, not as a contact."""
    html = "<p>e.g. jane.diaz@stripe.com</p><p>Reach us at careers@stripe.com</p>"
    assert extract_emails(html, include_personal_from_body=False) == ["careers@stripe.com"]


def test_a_mailto_keeps_a_personal_address_even_on_a_website():
    html = '<a href="mailto:jane.diaz@stripe.com">Jane Diaz</a>'
    assert extract_emails(html, include_personal_from_body=False) == ["jane.diaz@stripe.com"]


def test_job_descriptions_keep_named_recruiter_addresses():
    """In a posting, a named recruiter's address is the best contact on offer."""
    text = "Send your CV to priya.sharma@acme.com before Friday."
    assert extract_emails(text) == ["priya.sharma@acme.com"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Priya Nair", True),
        ("Ana Maria Silva", True),
        ("Email us", False),          # a label, not a name
        ("careers@acme.com", False),
        ("Careers", False),           # single word
        ("get in touch today please now", False),
    ],
)
def test_looks_like_person_name(text, expected):
    assert looks_like_person_name(text) is expected


# ---------- ranking ----------

def test_source_decides_between_comparable_mailboxes():
    """Same kind of mailbox: the one printed in the posting wins."""
    assert score_contact("careers@acme.com", "job_description") > score_contact(
        "careers@acme.com", "company_site"
    )


def test_a_hiring_mailbox_can_outrank_a_better_sourced_wrong_desk():
    """careers@ on the company site beats a sales@ that happened to be in a posting."""
    assert score_contact("careers@acme.com", "company_site") > score_contact(
        "sales@acme.com", "job_description"
    )


def test_hiring_mailbox_outranks_off_topic_within_a_source():
    assert score_contact("careers@acme.com", "company_site") > score_contact(
        "sales@acme.com", "company_site"
    )


def test_guesses_rank_below_anything_observed():
    assert score_contact("careers@acme.com", "pattern") < score_contact(
        "sales@acme.com", "company_site"
    )


def test_score_reads_dotted_local_parts():
    assert score_contact("hr.india@acme.com", "company_site") > score_contact(
        "billing.india@acme.com", "company_site"
    )


def test_rank_keeps_the_strongest_origin_of_a_duplicate():
    contacts = [
        Contact(company="Acme", email="careers@acme.com", source="pattern", confidence=0.4),
        Contact(company="Acme", email="careers@acme.com", source="company_site", confidence=0.85),
        Contact(company="Acme", email="hr@acme.com", source="company_site", confidence=0.5),
    ]
    ranked = rank(contacts)
    assert [c.email for c in ranked] == ["careers@acme.com", "hr@acme.com"]
    assert ranked[0].source == "company_site"


def test_rank_carries_a_name_from_the_weaker_duplicate():
    contacts = [
        Contact(company="Acme", email="p@acme.com", source="company_site",
                name="Priya Nair", confidence=0.5),
        Contact(company="Acme", email="p@acme.com", source="job_description", confidence=0.9),
    ]
    assert rank(contacts)[0].name == "Priya Nair"


# ---------- domain resolution ----------

@pytest.mark.parametrize(
    "company,expected",
    [
        ("HighRadius Inc.", "highradius"),
        ("Acme Private Limited", "acme"),
        ("Zeta Ltd", "zeta"),
        ("Mind Tickle", "mindtickle"),
    ],
)
def test_company_slug_strips_legal_suffixes(company, expected):
    assert company_slug(company) == expected


def test_domain_candidates_lead_with_the_configured_domain(settings):
    scoped = dataclasses.replace(
        settings,
        recruiter=dataclasses.replace(
            settings.recruiter, company_domains={"datadog": "datadoghq.com"}
        ),
    )
    candidates = domain_candidates("Datadog", scoped)
    assert candidates[0] == "datadoghq.com"
    assert "datadog.com" in candidates  # guesses still follow as fallbacks


def test_page_mentions_company_rejects_a_parked_domain():
    assert page_mentions_company("<h1>Welcome to Acme</h1>", "Acme Inc") is True
    assert page_mentions_company("<h1>This domain is for sale</h1>", "Acme Inc") is False


def test_resolve_domain_skips_a_responding_domain_that_is_not_the_company(settings):
    fetcher = FakeFetcher({
        "https://acme.com/": "<h1>Buy this domain</h1>",
        "https://acme.io/": "<h1>Acme — we build things</h1>",
    })
    resolved = resolve_domain("Acme", fetcher, settings)
    assert resolved.domain == "acme.io"
    assert resolved.configured is False  # name-matched only, never confirmed


def test_resolve_domain_trusts_a_configured_domain_without_a_name_match(settings):
    """A domain the user named explicitly shouldn't be rejected for a logo-only homepage."""
    scoped = dataclasses.replace(
        settings,
        recruiter=dataclasses.replace(settings.recruiter, company_domains={"acme": "acme-corp.io"}),
    )
    fetcher = FakeFetcher({"https://acme-corp.io/": "<html><img src='logo.svg'></html>"})
    resolved = resolve_domain("Acme", fetcher, scoped)
    assert resolved == ResolvedDomain("acme-corp.io", configured=True)


def test_resolve_domain_returns_none_when_nothing_responds(settings):
    assert resolve_domain("Nonexistent Co", FakeFetcher({}), settings) is None


def test_a_disallowed_configured_domain_ends_the_search(settings):
    """Told no by the company's own site, don't go looking for another door."""
    scoped = dataclasses.replace(
        settings,
        recruiter=dataclasses.replace(settings.recruiter, company_domains={"acme": "acme.com"}),
    )
    fetcher = FakeFetcher(
        pages={"https://acme.io/": "<h1>Acme</h1>"},
        disallowed={"https://acme.com/"},
    )
    assert resolve_domain("Acme", fetcher, scoped) is None
    assert fetcher.requested == []  # gave up rather than probing acme.io


def test_a_disallowed_guess_only_rules_out_that_guess(settings):
    """An unrelated squatter on acme.com shouldn't cost us the real acme.io."""
    fetcher = FakeFetcher(
        pages={"https://acme.io/": "<h1>Acme</h1>"},
        disallowed={"https://acme.com/"},
    )
    assert resolve_domain("Acme", fetcher, settings).domain == "acme.io"


# ---------- the three sources ----------

def test_contacts_from_job_descriptions_reads_stored_postings():
    job_id = insert_job(description="Mail your resume to hiring@acme.com")
    from agents.recruiter_agent import jobs_for_company

    contacts = contacts_from_job_descriptions("Acme", jobs_for_company("Acme"))
    assert [c.email for c in contacts] == ["hiring@acme.com"]
    assert contacts[0].job_id == job_id
    assert contacts[0].verified is True


def test_contacts_from_company_site_respects_the_page_cap(settings):
    pages = {f"https://acme.com{path}": "<p>careers@acme.com</p>"
             for path in settings.recruiter.careers_paths}
    fetcher = FakeFetcher(pages)
    scoped = dataclasses.replace(
        settings, recruiter=dataclasses.replace(settings.recruiter, max_pages_per_company=2)
    )
    contacts_from_company_site(
        "Acme", ResolvedDomain("acme.com", configured=True), fetcher, scoped
    )
    assert len(fetcher.requested) == 2


def test_an_unconfirmed_domain_discounts_what_it_yields(settings):
    """A lookalike domain that names the company is evidence, not proof."""
    pages = {"https://acme.com/": "<p>careers@acme.com</p>"}
    confirmed = contacts_from_company_site(
        "Acme", ResolvedDomain("acme.com", configured=True), FakeFetcher(pages), settings
    )
    guessed = contacts_from_company_site(
        "Acme", ResolvedDomain("acme.com", configured=False), FakeFetcher(pages), settings
    )
    assert guessed[0].confidence < confirmed[0].confidence


def test_pattern_contacts_only_ever_uses_generic_aliases(settings):
    """The no-personal-address rule: guesses must be org mailboxes, never people."""
    contacts = pattern_contacts("Acme", "acme.com", settings)
    locals_used = {c.email.split("@")[0] for c in contacts}
    assert locals_used == set(settings.recruiter.generic_aliases)
    assert all("." not in local for local in locals_used)  # no firstname.lastname
    assert all(c.verified is False for c in contacts)


# ---------- storage ----------

def test_store_and_load_roundtrip():
    store([Contact(company="Acme", email="careers@acme.com", source="company_site",
                   source_url="https://acme.com/careers", confidence=0.85)])
    loaded = load_contacts("acme")
    assert len(loaded) == 1
    assert loaded[0].email == "careers@acme.com"
    assert loaded[0].verified is True


def test_store_is_idempotent_across_reruns():
    contact = Contact(company="Acme", email="careers@acme.com",
                      source="company_site", confidence=0.85)
    store([contact])
    store([contact])
    assert len(load_contacts("Acme")) == 1


def test_store_upgrades_a_guess_when_the_real_address_appears():
    guess = Contact(company="Acme", email="careers@acme.com", source="pattern", confidence=0.4)
    store([guess])
    observed = Contact(company="Acme", email="careers@acme.com", source="company_site",
                       source_url="https://acme.com/careers", confidence=0.85)
    store([observed])

    loaded = load_contacts("Acme")
    assert len(loaded) == 1
    assert loaded[0].source == "company_site"
    assert loaded[0].verified is True


def test_store_does_not_downgrade_an_observed_contact():
    store([Contact(company="Acme", email="careers@acme.com",
                   source="company_site", confidence=0.85)])
    store([Contact(company="Acme", email="careers@acme.com",
                   source="pattern", confidence=0.4)])
    assert load_contacts("Acme")[0].source == "company_site"


# ---------- orchestration ----------

def test_discover_prefers_published_addresses_over_guesses(settings):
    insert_job(description="Apply via our site")
    fetcher = FakeFetcher({
        "https://acme.com/": "<h1>Acme</h1>",
        "https://acme.com/careers": '<a href="mailto:talent@acme.com">Talent team</a>',
    })
    contacts = discover("Acme", fetcher=fetcher, settings=settings)

    assert [c.email for c in contacts] == ["talent@acme.com"]
    assert all(c.source != "pattern" for c in contacts)


def test_discover_falls_back_to_aliases_only_when_nothing_is_published(settings):
    scoped = dataclasses.replace(
        settings,
        recruiter=dataclasses.replace(settings.recruiter, company_domains={"acme": "acme.com"}),
    )
    fetcher = FakeFetcher({"https://acme.com/": "<h1>Acme</h1><p>No email here</p>"})
    contacts = discover("Acme", fetcher=fetcher, settings=scoped)

    assert contacts
    assert all(c.source == "pattern" for c in contacts)
    assert all(not c.verified for c in contacts)


def test_discover_never_invents_aliases_at_a_guessed_domain(settings):
    """
    The meesho.io case: the configured domain 403s, a lookalike answers, and
    careers@<lookalike> would be a guessed mailbox at a guessed company.
    """
    fetcher = FakeFetcher({"https://acme.io/": "<h1>Acme</h1><p>No email here</p>"})
    assert discover("Acme", fetcher=fetcher, settings=settings) == []


def test_discover_returns_nothing_when_the_company_cannot_be_located(settings):
    assert discover("Ghost Corp", fetcher=FakeFetcher({}), settings=settings) == []


def test_discover_persists_what_it_finds(settings):
    fetcher = FakeFetcher({
        "https://acme.com/": "<h1>Acme</h1>",
        "https://acme.com/contact": "<p>hr@acme.com</p>",
    })
    discover("Acme", fetcher=fetcher, settings=settings)
    assert [c.email for c in load_contacts("Acme")] == ["hr@acme.com"]
