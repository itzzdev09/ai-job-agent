"""
Who is actually worth writing to.

The first version of this asked one question - does the headline contain a
hiring word - and got two things badly wrong. It counted every fresher whose
headline says "Aspiring HR Professional | Open to Work" as a hiring contact,
and it missed the single most valuable target in Indian startup hiring: the
founder. At a twenty-person company there is no recruiter; the person who
decides is the one whose title says CEO or CTO, and a keyword list built around
the word "recruiter" throws them away.

So this classifies into roles rather than answering yes/no, because the right
message differs by who you are writing to:

- `decision_maker`  - founder, CTO, engineering head at a small company. Highest
                      value for a fresher: they can say yes on the spot.
- `hiring_staff`    - in-house recruiter, HR, talent acquisition. The intended
                      reader of a careers inbox.
- `agency_recruiter`- third-party staffing. Sometimes useful, but they are
                      selling you to their client, not hiring you, so they rank
                      below in-house contacts.
- `job_seeker`      - the expensive false positive. Someone hunting for HR work
                      is not someone who can hire you, and mailing them wastes
                      a send and looks careless.
- `unrelated`       - everyone else.

Scoring is additive and inspectable rather than a single regex, so a
misclassification can be traced to the signal that caused it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# --- disqualifying signals -------------------------------------------------
# Checked first and absolutely: these mean the person is looking for work, not
# offering it, however many hiring words surround them.
JOB_SEEKER_MARKERS = (
    "open to work", "opentowork", "open for work", "seeking", "looking for a job",
    "looking for opportunities", "looking for new opportunities", "aspiring",
    "job seeker", "actively looking", "immediate joiner", "available to join",
    "fresher seeking", "in search of", "want to join", "any leads",
)

# "Ex-Google recruiter" is a past role; "Student at X" is not hiring anyone.
PAST_OR_STUDENT_MARKERS = ("ex-", "ex ", "former", "student at", "pursuing", "undergraduate")

# --- positive signals ------------------------------------------------------
# Weighted by how directly the title implies authority over a hire.
DECISION_MAKER_TITLES = {
    "founder": 5, "co-founder": 5, "cofounder": 5, "ceo": 5, "cto": 5,
    "managing director": 4, "director of engineering": 4, "vp engineering": 4,
    "head of engineering": 4, "engineering manager": 3, "head of product": 3,
    "head of data": 3, "chief": 4, "owner": 4, "proprietor": 3,
}

HIRING_STAFF_TITLES = {
    "talent acquisition": 5, "technical recruiter": 5, "recruiter": 4,
    "recruitment": 4, "recruiting": 4, "hiring manager": 5, "head of talent": 5,
    "hr manager": 4, "hr business partner": 4, "hrbp": 4, "human resources": 4,
    "people operations": 4, "people ops": 4, "talent partner": 4,
    "hiring partner": 4, "hiring specialist": 4, "recruitment partner": 4,
    "campus recruit": 5, "campus hiring": 5, "university recruit": 5,
    "sourcer": 3, "staffing": 3, "hr executive": 3, "hr": 2, "people": 1,
    "talent": 2, "culture": 1,
}

# Third-party staffing firms. Their headline reads like in-house HR, but they
# work for a client, so they are scored as their own category.
AGENCY_MARKERS = (
    "staffing", "consultancy", "consulting services", "recruitment agency",
    "recruitment firm", "hr solutions", "manpower", "placement", "talent solutions",
    "hiring partner", "rpo", "headhunt",
)

# A headline that says "we are hiring" is a live signal regardless of title.
ACTIVELY_HIRING_MARKERS = ("hiring", "we're hiring", "we are hiring", "join our team", "now hiring")

CATEGORIES = ("decision_maker", "hiring_staff", "agency_recruiter", "job_seeker", "unrelated")

# Below this, a positive category isn't confident enough to act on.
CONTACTABLE_THRESHOLD = 3


@dataclass
class Classification:
    """What a contact is, why, and whether to write to them."""

    category: str
    score: int = 0
    signals: list[str] = field(default_factory=list)
    at_target_company: bool = False

    @property
    def is_contactable(self) -> bool:
        """True if this is someone worth spending a send on."""
        if self.category in {"job_seeker", "unrelated"}:
            return False
        return self.score >= CONTACTABLE_THRESHOLD

    @property
    def priority(self) -> int:
        """Ordering for the outreach queue. Lower is better."""
        order = {"decision_maker": 0, "hiring_staff": 1, "agency_recruiter": 2}
        return order.get(self.category, 9)

    def explain(self) -> str:
        return f"{self.category} (score {self.score}: {', '.join(self.signals) or 'no signals'})"


def _normalize(text: str) -> str:
    """Lowercase and flatten punctuation so 'Co-Founder' and 'co founder' match alike."""
    lowered = (text or "").lower()
    lowered = lowered.replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[|/,·•\-–—]+", " ", lowered)).strip()


def _mentions_company(headline: str, company: str) -> bool:
    """True if the headline names the company we're targeting."""
    if not company:
        return False
    slug = re.sub(r"[^a-z0-9]+", "", company.lower())
    return bool(slug) and slug in re.sub(r"[^a-z0-9]+", "", headline.lower())


def classify(headline: str, company: str = "", name: str = "") -> Classification:
    """
    Work out what kind of contact this is from their headline.

    Order matters: disqualifiers are applied before any positive scoring,
    because a headline can contain both ("Aspiring HR Professional seeking
    opportunities") and in that case the disqualifier is the true signal.
    """
    normalized = _normalize(headline)
    signals: list[str] = []

    if not normalized:
        return Classification(category="unrelated", signals=["no headline"])

    # --- disqualify first ---
    seeker_hits = [marker for marker in JOB_SEEKER_MARKERS if marker in normalized]
    if seeker_hits:
        return Classification(
            category="job_seeker", score=0, signals=[f"job-seeking: {seeker_hits[0]!r}"]
        )

    past_hits = [marker for marker in PAST_OR_STUDENT_MARKERS if normalized.startswith(marker)
                 or f" {marker}" in normalized]
    if past_hits:
        return Classification(
            category="job_seeker", score=0, signals=[f"past/student role: {past_hits[0]!r}"]
        )

    at_company = _mentions_company(headline, company)
    if at_company:
        signals.append(f"names {company}")

    # --- score the positive categories ---
    decision_score = 0
    for title, weight in DECISION_MAKER_TITLES.items():
        if title in normalized:
            decision_score = max(decision_score, weight)
            signals.append(f"decision-maker title {title!r}")

    hiring_score = 0
    for title, weight in HIRING_STAFF_TITLES.items():
        if title in normalized:
            hiring_score = max(hiring_score, weight)
            signals.append(f"hiring title {title!r}")

    is_agency = any(marker in normalized for marker in AGENCY_MARKERS)
    if is_agency:
        signals.append("third-party staffing")

    if any(marker in normalized for marker in ACTIVELY_HIRING_MARKERS):
        signals.append("says they are hiring")
        hiring_score += 2
        if decision_score:
            decision_score += 1

    # Naming the target company is corroboration, not a qualification on its own.
    bonus = 1 if at_company else 0

    if is_agency and hiring_score:
        return Classification("agency_recruiter", hiring_score + bonus, signals, at_company)

    if decision_score >= hiring_score and decision_score > 0:
        return Classification("decision_maker", decision_score + bonus, signals, at_company)

    if hiring_score > 0:
        return Classification("hiring_staff", hiring_score + bonus, signals, at_company)

    return Classification("unrelated", 0, signals or ["no hiring signal"], at_company)


def rank_contacts(classified: list[tuple[object, Classification]]) -> list[tuple[object, Classification]]:
    """
    Order contacts for outreach: best category first, then strength of signal.

    Decision-makers lead because at the company sizes this project targets they
    can say yes without a process; agency recruiters trail because they are
    selling you on, not hiring you.
    """
    return sorted(
        [pair for pair in classified if pair[1].is_contactable],
        key=lambda pair: (pair[1].priority, -pair[1].score),
    )
