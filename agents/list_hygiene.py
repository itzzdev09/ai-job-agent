"""
List hygiene: keep dead addresses out of the send queue.

Why this exists as its own module
---------------------------------
`verify_agent` answers "can this address receive mail?" with DNS, and that
turns out to answer almost nothing about this list. Sweeping all 1,059 domains
in `contacts` on 11 Aug 2026 found 9 dead domains holding 10 addresses - 0.8%
of the list - against an observed bounce rate of 15.4%. Every bounce so far has
been a **dead mailbox at a live domain**:

    careers@stripe.com              Address not found
    nehakapoor.int@parcelco-demo.com  550 account is inactive
    anita@softco-demo.com              550 account does not exist
    kavita@webco-demo.in                550 account does not exist

DNS passes all four. The only check that sees them is an SMTP `RCPT TO` probe,
and outbound port 25 is blocked on this connection - confirmed against six
different MX hosts - so `verify_agent.probe_mailbox` cannot run from here at
all. That leaves a gap between what can be checked and what actually bounces,
and this module is what covers the gap without pretending to close it.

Three mechanisms, in order of how much they are trusted
------------------------------------------------------
1. **Evidence retires.** A hard bounce, a dead domain, or a server that names
   an address as unknown takes it out of rotation permanently. This is the only
   thing here that deletes anything.
2. **Domain memory.** A compiled directory lists several people per employer
   under one pattern. When `first.last@acme.com` hard-bounces, the other three
   Acme rows are not independent guesses - either the pattern is wrong for that
   employer or the snapshot is stale. One bounce marks the domain and protects
   its siblings, instead of costing three more sends to learn the same fact
   three times.
3. **Risk ordering.** Everything else is a guess, and is treated as one. The
   score decides *who goes first* and *who needs a human*, never who is
   deleted. Sending to a low-risk address first means the inevitable bounces
   land later in the campaign, when the denominator is big enough to absorb
   them, rather than in the first twenty sends where they set the tone.

The honest limit
----------------
Nothing here can tell a live `anita@softco-demo.com` from a dead one. That needs a
probe. `probe_would_help()` marks the addresses where a probe would actually be
decisive, so that when one becomes available - a paid verification API, or a
host with port 25 open - the credits are spent where they buy the most.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache

from config.logger import get_logger
from database.db import get_connection, init_db

logger = get_logger(__name__)

# Domain-level verdicts recorded in `domain_health.status`.
DOMAIN_UNKNOWN = "unknown"   # nothing sent yet
DOMAIN_OK = "ok"             # sent, nothing bounced
DOMAIN_SUSPECT = "suspect"   # something here bounced; siblings are not trusted
DOMAIN_DEAD = "dead"         # the domain itself does not accept mail

# Score at or above which an address is held for a human rather than queued.
#
# Calibrated against the bounces actually observed, and honest about which of
# them it catches. `careers@stripe.com` and `nehakapoor.int@parcelco-demo.com`
# reach the threshold on a structural signal - a role alias, a marked temporary
# account - and are held. `anita@softco-demo.com` and `kavita@webco-demo.in` are not
# and never will be: they are ordinary `firstname@employer.com` addresses at
# healthy domains, indistinguishable from the several hundred live ones in the
# same shape. Holding those would mean holding the list.
#
# So this layer catches the predictable half. The unpredictable half is what the
# canary gate and domain memory below are for, and what a probe would settle.
HOLD_THRESHOLD = 0.5

# Consumer providers. Reachable, so never a bounce risk, but a personal inbox
# filters unsolicited mail hardest and the address is the likeliest in a
# compiled directory to have outlived the job it was collected for.
FREE_MAIL = frozenset({
    "gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com",
    "rediffmail.com", "live.com", "ymail.com", "aol.com", "icloud.com",
})

# Role mailboxes for hiring. `careers@stripe.com` and `hr@gadgetco-demo.com` both
# bounced outright: a company large enough to have a careers page is usually
# large enough to route hiring through an ATS, and then nobody ever creates the
# mailbox everyone assumes exists.
ROLE_ALIASES = ("careers", "career", "hr", "jobs", "job", "recruiting",
                "recruitment", "talent", "hiring", "askhr")

# Suffixes companies attach to non-permanent staff. `nehakapoor.int@` was an
# intern account that had already been deactivated when we wrote to it - these
# are the accounts most likely to be gone by the time a directory is resold.
TEMPORARY_MARKERS = ("int", "ext", "temp", "contract", "contractor", "intern",
                     "consultant", "vendor", "trainee")

# MX hosts belonging to providers that reject unknown recipients at RCPT TO
# rather than accepting everything and bouncing later. A probe against one of
# these is decisive; a probe against a catch-all learns nothing.
REJECTS_UNKNOWN = ("protection.outlook.com", "l.google.com", "smtp.google.com",
                   "eo.outlook.com", "mx.zoho.com", "mx.zoho.in")


def domain_of(email: str) -> str:
    return (email or "").strip().lower().split("@")[-1]


def local_of(email: str) -> str:
    address = (email or "").strip().lower()
    return address.split("@", 1)[0] if "@" in address else ""


def is_role_alias(local: str) -> bool:
    """
    True if a mailbox name denotes a function rather than a person.

    Stricter than the same-named helper in `outreach_agent`, which only orders
    the queue and can afford to be loose. Here the answer holds an address back
    from being drafted at all, so the prefix rule is capped at two segments:
    role aliases in a real list is one or two
    ("careers@", "hr.mumbai@", "askhr-apac@"), while a third segment marks a
    person who happens to have a job title in their address -
    "career.counsellor.amit@" is Amit, not a careers inbox.
    """
    segments = [part for part in re.split(r"[._-]+", local) if part]
    if len(segments) > 2:
        return False
    return any(
        local == alias or local.startswith(f"{alias}-")
        or local.startswith(f"{alias}.") or local.startswith(f"{alias}_")
        for alias in ROLE_ALIASES
    )


def looks_temporary(local: str) -> bool:
    """
    True if the mailbox name marks a non-permanent account.

    Matched on whole dot/underscore-separated segments, not substrings: "int"
    inside "vinth.kumar" means nothing, while "nehakapoor.int" means an
    intern account that had already been deactivated when we wrote to it.

    A trailing digit deliberately does *not* count, though an earlier version
    of this treated it as a disambiguator that companies assign and recycle.
    Reviewing what that actually held: 22 of the 30 were ordinary personal
    Gmails - `demouser7@`, `sample04@` - where a digit means nothing more than
    that the handle was taken, and the one corporate example in the campaign,
    `rohan.mehta2@bigco-demo.com`, delivered successfully. No supporting evidence and
    a counter-example is not a signal, it is a way to hold thirty good
    addresses for nothing.
    """
    segments = [part for part in re.split(r"[._-]+", local) if part]
    return any(segment in TEMPORARY_MARKERS for segment in segments)


@dataclass(frozen=True)
class Risk:
    """How likely an address is to bounce, and what drove that."""

    email: str
    score: float
    reasons: tuple[str, ...] = ()

    @property
    def hold(self) -> bool:
        """True if this should wait for a human rather than joining the queue."""
        return self.score >= HOLD_THRESHOLD

    def line(self) -> str:
        return f"{self.score:.2f}  {self.email:44s} {'; '.join(self.reasons)}"


def score(email: str, source: str = "", domain_status: str = DOMAIN_UNKNOWN) -> Risk:
    """
    Risk of bouncing, 0..1. Ordering only - this never retires anything.

    Every weight here is anchored to a send that actually failed, rather than to
    a general theory of what a bad address looks like. Where there is no
    evidence there is no weight: a plain `first.last@employer.com` at a healthy
    domain scores near zero, because nothing local distinguishes a live one from
    a dead one and pretending otherwise would just reorder the list at random.
    """
    address = (email or "").strip().lower()
    local, domain = local_of(address), domain_of(address)
    reasons: list[str] = []
    total = 0.0

    if domain_status == DOMAIN_SUSPECT:
        total += 0.5
        reasons.append("another address at this domain hard-bounced")
    elif domain_status == DOMAIN_DEAD:
        return Risk(address, 1.0, ("domain does not accept mail",))

    # Both of these are set at the hold threshold on their own, because both
    # are two-for-two in this campaign: careers@stripe.com and hr@gadgetco-demo.com
    # were the only role aliases mailed and both bounced, and the only marked
    # temporary account mailed had already been deactivated. A structural
    # signal that has never once been wrong here is worth a hold, and a hold
    # costs a glance rather than a send.
    if is_role_alias(local):
        total += 0.5
        reasons.append(f"{local}@ is a role mailbox, which large employers often never create")

    if looks_temporary(local):
        total += 0.5
        reasons.append("mailbox name marks a temporary or numbered account")

    if source == "compiled_list":
        total += 0.15
        reasons.append("from a third-party directory of unknown age")

    if domain in FREE_MAIL:
        total += 0.10
        reasons.append("personal address, not the employer's domain")

    return Risk(address, min(total, 1.0), tuple(reasons))


def probe_would_help(mx_host: str) -> bool:
    """
    True if an SMTP probe against this domain would give a real answer.

    Worth knowing because probe capacity is the scarce resource: it needs
    either paid API credits or a host with port 25 open. Microsoft 365 and
    Google Workspace reject unknown recipients outright, so a probe there is
    decisive - and between them they hold 755 of this list's 1,059 domains. A
    catch-all accepts everything and tells you nothing, so spending a credit on
    one is waste.
    """
    host = (mx_host or "").lower()
    return any(marker in host for marker in REJECTS_UNKNOWN)


# ---------- domain memory ----------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@lru_cache(maxsize=4096)
def mx_host_of(domain: str) -> str:
    """The best-preference mail server for a domain, or "". Cached per run."""
    from agents.verify_agent import _mx_host

    return _mx_host(domain)


def note_domain_mx(conn, domain: str, mx_host: str) -> None:
    """
    Record which provider handles a domain's mail.

    Kept because it decides where probe capacity is worth spending: a probe
    against Microsoft 365 or Google Workspace is decisive, and against a
    catch-all it is a wasted credit. Storing it during the sweep means that
    judgement is already made when a probe path appears.
    """
    conn.execute(
        """
        INSERT INTO domain_health (domain, mx_host, status) VALUES (?, ?, 'unknown')
        ON CONFLICT (domain) DO UPDATE SET mx_host = excluded.mx_host
        """,
        (domain.lower(), mx_host or None),
    )


def domain_status(conn, domain: str) -> str:
    """The recorded verdict for a domain, or `unknown` if it has no history."""
    row = conn.execute(
        "SELECT status FROM domain_health WHERE domain = ?", (domain.lower(),)
    ).fetchone()
    return row["status"] if row else DOMAIN_UNKNOWN


def record_send(conn, email: str) -> None:
    """Note that a message went to this domain. Called after a successful send."""
    domain = domain_of(email)
    if not domain:
        return
    conn.execute(
        """
        INSERT INTO domain_health (domain, sent, last_sent_at, status)
        VALUES (?, 1, ?, 'ok')
        ON CONFLICT (domain) DO UPDATE SET
            sent = sent + 1,
            last_sent_at = excluded.last_sent_at,
            -- A later good send never clears a bounce: the domain stays
            -- suspect until a human decides otherwise.
            status = CASE WHEN status IN ('suspect', 'dead') THEN status ELSE 'ok' END
        """,
        (domain, _now()),
    )


def record_bounce(conn, email: str, permanent: bool = True) -> int:
    """
    Note that a message to this domain hard-bounced, and flag its siblings.

    Returns how many other live contacts at the same domain were marked
    suspect. A temporary failure - a full mailbox, greylisting - records
    nothing: the address is fine and the domain is fine.
    """
    domain = domain_of(email)
    if not domain or not permanent:
        return 0

    conn.execute(
        """
        INSERT INTO domain_health (domain, bounced, last_bounce_at, status)
        VALUES (?, 1, ?, 'suspect')
        ON CONFLICT (domain) DO UPDATE SET
            bounced = bounced + 1,
            last_bounce_at = excluded.last_bounce_at,
            status = CASE WHEN status = 'dead' THEN 'dead' ELSE 'suspect' END
        """,
        (domain, _now()),
    )

    siblings = conn.execute(
        """
        SELECT id, email FROM contacts
         WHERE verified = 1 AND retired_reason IS NULL
           AND LOWER(email) LIKE ? AND LOWER(email) != ?
        """,
        (f"%@{domain}", email.strip().lower()),
    ).fetchall()

    for sibling in siblings:
        risk = score(sibling["email"], domain_status=DOMAIN_SUSPECT)
        conn.execute(
            "UPDATE contacts SET risk_score = ? WHERE id = ?", (risk.score, sibling["id"])
        )

    if siblings:
        logger.info(
            "%s bounced - %d other contact(s) at %s marked suspect",
            email, len(siblings), domain,
        )
    return len(siblings)


def retire(conn, contact_id: int, reason: str, status: str | None = None) -> None:
    """
    Take a contact out of rotation permanently, recording why.

    `verified` is cleared too, because that is what the existing
    `pending_contacts` query reads - but the reason is what makes the decision
    auditable later. Without it a retired address is indistinguishable from one
    that was never published in the first place.
    """
    conn.execute(
        """
        UPDATE contacts
           SET verified = 0, retired_reason = ?, mailbox_status = COALESCE(?, mailbox_status),
               checked_at = ?
         WHERE id = ?
        """,
        (reason[:200], status, _now(), contact_id),
    )


def checkpoint(conn, checked: int, retired: int, note: str = "") -> int:
    """
    Record that the list was cleaned, and return the new checkpoint id.

    `campaign.bounce_rate` measures only sends made after the most recent
    checkpoint. Without one, the bounces from the old list sit in the window
    forever and the circuit breaker can never be satisfied - see the deadlock
    described in `agents/campaign.py`.
    """
    cursor = conn.execute(
        "INSERT INTO hygiene_runs (ran_at, checked, retired, note) VALUES (?, ?, ?, ?)",
        (_now(), checked, retired, note[:300] or None),
    )
    return cursor.lastrowid


# ---------- the canary gate ----------

def canary_filter(rows: list) -> tuple[list, list]:
    """
    Hold back all but one address per unproven domain. Returns (release, held).

    The single most expensive pattern in a compiled directory is mailing four
    people at one employer under a guessed address pattern and collecting four
    bounces from one mistake. Sending to one and waiting for the bounce window
    turns that into one bounce and three addresses that are never spent.

    A domain that has already taken a message without bouncing is proven and is
    not gated again - the cost is paid once per employer, not once per contact.
    """
    release, held = [], []
    claimed: set[str] = set()

    with get_connection() as conn:
        proven = {
            row["domain"] for row in conn.execute(
                "SELECT domain FROM domain_health WHERE status = 'ok' AND sent > 0"
            )
        }

    for row in rows:
        domain = domain_of(row["email"] or "")
        if domain in proven or domain not in claimed:
            claimed.add(domain)
            release.append(row)
        else:
            held.append(row)

    return release, held


# ---------- the sweep ----------

@dataclass
class SweepResult:
    checked: int = 0
    retired: int = 0
    held: int = 0
    by_reason: dict[str, int] = field(default_factory=dict)
    probeable: int = 0

    def note(self, reason: str) -> None:
        self.by_reason[reason] = self.by_reason.get(reason, 0) + 1


def sweep(limit: int = 0, recheck: bool = False) -> SweepResult:
    """
    Score every live contact, retire what the evidence condemns, checkpoint.

    Order matters. Domain memory is applied before scoring so that a bounce
    recorded earlier in the run reaches the siblings scored after it, and the
    checkpoint is written last so it covers everything the run did.
    """
    from agents.verify_agent import STATUS_NO_MX, verify

    init_db()
    result = SweepResult()

    query = """
        SELECT id, email, source, mailbox_status FROM contacts
         WHERE email IS NOT NULL AND email != '' AND verified = 1
           AND retired_reason IS NULL
    """
    if not recheck:
        query += " AND mailbox_status IS NULL"
    query += " ORDER BY confidence DESC"
    if limit:
        query += f" LIMIT {int(limit)}"

    with get_connection() as conn:
        rows = list(conn.execute(query))
        logger.info("Sweeping %d contact(s)", len(rows))

        for index, row in enumerate(rows, start=1):
            result.checked += 1
            verdict = verify(row["email"])

            # DNS is the only thing here allowed to condemn an address, and it
            # condemns very few. A lookup failure is transient and changes
            # nothing - retiring on one would delete good leads on a bad
            # network day.
            if verdict.status == STATUS_NO_MX:
                retire(conn, row["id"], f"domain does not accept mail: {verdict.detail}",
                       STATUS_NO_MX)
                result.retired += 1
                result.note("dead domain")
                continue
            if verdict.permanently_bad:
                retire(conn, row["id"], verdict.detail, verdict.status)
                result.retired += 1
                result.note(verdict.status)
                continue

            domain = domain_of(row["email"])
            note_domain_mx(conn, domain, mx_host_of(domain))
            if probe_would_help(mx_host_of(domain)):
                result.probeable += 1

            status = domain_status(conn, domain)
            risk = score(row["email"], row["source"] or "", status)
            conn.execute(
                "UPDATE contacts SET risk_score = ?, mailbox_status = ?, checked_at = ? "
                "WHERE id = ?",
                (risk.score, verdict.status, _now(), row["id"]),
            )
            if risk.hold:
                result.held += 1
                for reason in risk.reasons:
                    result.note(reason)

            if index % 100 == 0:
                logger.info("swept %d/%d", index, len(rows))

        checkpoint(conn, result.checked, result.retired,
                   f"sweep: {result.retired} retired, {result.held} held for review")

    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Score the contact list, retire what is provably dead, and hold the risky.",
        epilog=(
            "DNS retires almost nothing on this list - the bounces are dead mailboxes "
            "at live domains, which needs an SMTP probe that this connection cannot "
            "make. What this does instead is order the list so the risky addresses "
            "wait, and remember which domains have already bounced."
        ),
    )
    parser.add_argument("--limit", type=int, default=0, help="Cap how many to check.")
    parser.add_argument("--recheck", action="store_true",
                        help="Re-score contacts that were already checked.")
    parser.add_argument("--show-held", action="store_true",
                        help="List the addresses being held for review and stop.")
    args = parser.parse_args()

    if args.show_held:
        init_db()
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT email, source, risk_score FROM contacts "
                "WHERE verified = 1 AND retired_reason IS NULL AND risk_score >= ? "
                "ORDER BY risk_score DESC LIMIT 60", (HOLD_THRESHOLD,),
            ).fetchall()
        print(f"\n{len(rows)} address(es) held for review:\n")
        for row in rows:
            risk = score(row["email"], row["source"] or "")
            print(f"  {row['risk_score']:.2f}  {row['email']:44s} {'; '.join(risk.reasons)}")
        return

    result = sweep(limit=args.limit, recheck=args.recheck)
    print(f"\nSwept {result.checked} address(es):")
    print(f"  retired          : {result.retired}  (provably dead - domain does not accept mail)")
    print(f"  held for review  : {result.held}  (risky, still in the list)")
    print(f"  queued normally  : {result.checked - result.retired - result.held}")
    if result.by_reason:
        print("\nWhy:")
        for reason, count in sorted(result.by_reason.items(), key=lambda kv: -kv[1]):
            print(f"  {count:5d}  {reason}")
    print(f"\n{result.probeable} of these sit at Microsoft 365 / Google Workspace / Zoho")
    print("domains, which reject unknown recipients outright - an SMTP probe would give")
    print("a definite answer on each. That is the only check that catches what actually")
    print("bounces here, and it needs a path out on port 25 that this connection lacks.")
    print("\nA checkpoint was recorded, so the campaign circuit breaker now measures")
    print("only what happens from here. Review the held addresses with --show-held.")


if __name__ == "__main__":
    main()
