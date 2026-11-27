"""
Pre-send address verification.

A bounce is not a wasted email, it is a charge against the sending account.
Mailbox providers score a sender on how often their mail lands on addresses
that do not exist, and that score decides whether *later* mail reaches an inbox
or a spam folder. The account sending here is the one recruiters reply to, so
its reputation is the campaign's most valuable asset and the easiest to spend.

The evidence for doing this at all is local: of five carefully chosen sends on
08 Aug 2026, two bounced - and the compiled directory now in `contacts` holds
over a thousand addresses of unknown age.

What is checked, and what deliberately is not
---------------------------------------------
Checked: syntax, then whether the domain publishes MX records - i.e. whether
anything anywhere is willing to receive mail for it. That is cheap, safe, and
catches the whole class of dead domains and typos, which is most of the junk.

**Not** checked: whether the individual mailbox exists. Establishing that means
opening an SMTP session against someone else's server and probing addresses
with RCPT TO. It is unreliable (most providers accept everything and sort it
out later), it is what address-harvesting tools do, and being seen doing it is
itself a way to get the sending IP blocklisted. The downside it protects
against is smaller than the downside of doing it.

So a `deliverable` verdict here means "this domain can receive mail", not "this
person exists". Only a real send settles that, which is why
`agents.inbox_agent` reads the bounces afterwards.

What the DNS check turned out to be worth
-----------------------------------------
Very little, on this list. Sweeping all 1,059 domains in `contacts` on 11 Aug
2026 found 9 dead domains holding 10 addresses - 0.8% - against a measured
bounce rate of 15.4%. Every bounce recorded so far has been a live domain with
a dead mailbox, which is precisely the case DNS cannot see. The check stays
because it is nearly free and the addresses it does catch are certain, but it
is not the thing standing between this account and a spam label.

The check that *would* work, and why it doesn't run here
-------------------------------------------------------
`probe_mailbox` below asks the recipient's server directly, and 755 of the
1,059 domains are on Microsoft 365, Google Workspace or Zoho, all of which
reject unknown recipients outright rather than accepting everything. A probe
would be decisive on roughly 70% of the list.

It cannot run from this machine: outbound port 25 is blocked, confirmed against
six separate MX hosts. So the probe is reached through a backend instead -
`smtp` when there is a path out on 25, `api` when a verification service is
doing the probing from its own infrastructure. Configure it under
`verification:` in config.yaml; with no backend configured the module does DNS
only and says so rather than reporting a false all-clear.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from functools import lru_cache

from config.logger import get_logger
from database.db import get_connection, init_db

logger = get_logger(__name__)

SYNTAX = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")

STATUS_OK = "deliverable"          # the domain accepts mail
STATUS_NO_MX = "no_mx"             # nothing will ever receive this
STATUS_BAD_SYNTAX = "bad_syntax"
STATUS_ERROR = "lookup_failed"     # transient: do not retire on this
STATUS_NO_MAILBOX = "no_mailbox"   # the server named this address as unknown
STATUS_CATCH_ALL = "catch_all"     # the server accepts anything; unknowable

FREE_MAIL = frozenset({
    "gmail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com",
    "rediffmail.com", "live.com", "ymail.com", "aol.com", "icloud.com",
})


@dataclass(frozen=True)
class Verdict:
    email: str
    status: str
    detail: str = ""

    @property
    def sendable(self) -> bool:
        return self.status == STATUS_OK

    @property
    def permanently_bad(self) -> bool:
        """True only for verdicts that can never improve. Never for lookup errors."""
        return self.status in (STATUS_NO_MX, STATUS_BAD_SYNTAX, STATUS_NO_MAILBOX)


# Public resolvers, tried before the system one.
#
# Not a preference - a correctness fix. This ISP's resolver does not answer MX
# queries for domains that do not exist; it times out instead of returning
# NXDOMAIN. A timeout is transient by definition, so `verify` treats it as
# "unknown" and retires nothing, and the effect was that 8 of the 9 genuinely
# dead domains in the list were invisible: a sweep on 11 Aug 2026 retired 1
# address where 8.8.8.8 and 1.1.1.1 both cleanly identify 10. The check that
# does the retiring cannot depend on a resolver that fails silently.
PUBLIC_RESOLVERS = ("8.8.8.8", "1.1.1.1")


def _resolver(timeout: float):
    """A resolver that asks public DNS, falling back to the system config."""
    import dns.resolver

    resolver = dns.resolver.Resolver()
    if PUBLIC_RESOLVERS:
        resolver.nameservers = list(PUBLIC_RESOLVERS)
    resolver.lifetime = timeout
    resolver.timeout = timeout
    return resolver


def _resolve(domain: str, record: str, timeout: float):
    """
    Look up a record, trying public DNS first and the system resolver second.

    The fallback matters on a network that blocks outbound DNS to anything but
    its own resolver - there the public servers are the ones that time out, and
    the system resolver, whatever its faults, is the only thing that answers.
    """
    import dns.resolver

    try:
        return _resolver(timeout).resolve(domain, record)
    except (dns.resolver.Timeout, dns.resolver.LifetimeTimeout, OSError):
        return dns.resolver.resolve(domain, record, lifetime=timeout)


@lru_cache(maxsize=4096)
def domain_has_mx(domain: str, timeout: float = 6.0) -> tuple[bool, str]:
    """
    Whether a domain publishes MX records. Cached - a list repeats domains.

    A domain with an A record but no MX can still receive mail by the fallback
    rule, so that case is treated as deliverable rather than dead.
    """
    try:
        import dns.resolver  # noqa: F401
    except ImportError:
        return True, "dnspython not installed - skipped"

    try:
        answers = _resolve(domain, "MX", timeout)
        return bool(answers), f"{len(answers)} MX record(s)"
    except Exception as exc:
        name = type(exc).__name__
        if name in ("NXDOMAIN", "NoNameservers"):
            return False, "domain does not resolve"
        if name == "NoAnswer":
            # No MX, but an A record still accepts mail under RFC 5321 fallback.
            try:
                _resolve(domain, "A", timeout)
                return True, "no MX, but an A record accepts mail"
            except Exception:
                return False, "no MX and no A record"
        if name in ("Timeout", "LifetimeTimeout"):
            raise TimeoutError(str(exc)) from exc
        return False, name


@lru_cache(maxsize=1)
def port_25_reachable(timeout: float = 8.0) -> bool:
    """
    Whether this machine can open outbound port 25 at all.

    Consumer ISPs block it almost universally to limit spam, and the user's
    connection is one of them. Without this check every probe returns a
    timeout that looks like a hostile mail server, and a run of those reads as
    "these addresses are questionable" when the truth is that no question was
    ever asked.
    """
    import socket

    probe = socket.socket()
    probe.settimeout(timeout)
    try:
        probe.connect(("gmail-smtp-in.l.google.com", 25))
        return True
    except Exception:
        return False
    finally:
        probe.close()


def _mx_host(domain: str) -> str:
    """The best-preference mail server for a domain, or ""."""
    try:
        answers = _resolve(domain, "MX", 8.0)
        best = min(answers, key=lambda record: record.preference)
        return str(best.exchange).rstrip(".")
    except Exception:
        return ""


def probe_mailbox(email: str, sender: str, timeout: float = 12.0) -> Verdict:
    """
    Ask the recipient's own mail server whether the mailbox exists.

    This is the only check that catches the failure actually costing us:
    `anita@softco-demo.com` and `kavita@webco-demo.in` both had healthy domains and
    dead mailboxes, so DNS passed them and the send bounced.

    The conversation stops at RCPT TO - no DATA is sent, so no mail is
    delivered and nothing appears in anyone's inbox.

    Two things make the result trustworthy or not:

    * **Catch-all domains.** Many servers accept every address and bounce
      later. A nonsense address is probed first; if the server accepts that
      too, its answers carry no information and the verdict is `catch_all`,
      which is explicitly *not* treated as bad.
    * **Ambiguity is never fatal.** Greylisting, tarpitting, blocks and
      timeouts all return `lookup_failed`. Only an explicit 5xx on a real
      address after the nonsense probe was refused retires a contact.
    """
    import smtplib
    import uuid

    if not port_25_reachable():
        return Verdict(
            email, STATUS_ERROR,
            "outbound port 25 is blocked on this connection - mailbox checking "
            "is not possible from here",
        )

    domain = email.split("@", 1)[1]
    host = _mx_host(domain)
    if not host:
        return Verdict(email, STATUS_ERROR, "no MX host to ask")

    nonsense = f"{uuid.uuid4().hex[:18]}@{domain}"
    try:
        server = smtplib.SMTP(host, 25, timeout=timeout)
        try:
            server.ehlo_or_helo_if_needed()
            server.mail(sender)

            control_code, _ = server.rcpt(nonsense)
            if 200 <= control_code < 300:
                return Verdict(email, STATUS_CATCH_ALL,
                               "server accepts any address - cannot be checked")

            code, message = server.rcpt(email)
            detail = message.decode("utf-8", "replace")[:120] if isinstance(message, bytes) else str(message)[:120]

            if 200 <= code < 300:
                return Verdict(email, STATUS_OK, f"mailbox accepted ({code})")
            if 500 <= code < 600:
                return Verdict(email, STATUS_NO_MAILBOX, f"{code} {detail}")
            return Verdict(email, STATUS_ERROR, f"{code} {detail}")
        finally:
            try:
                server.quit()
            except Exception:
                server.close()
    except Exception as exc:
        # Blocked, greylisted, timed out. Never a reason to retire an address.
        return Verdict(email, STATUS_ERROR, f"{type(exc).__name__}")


def _dig(payload, path: str):
    """Follow a dotted path into a decoded JSON body, or return None."""
    current = payload
    for key in path.split("."):
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return None
    return current


def probe_via_api(email: str, settings=None) -> Verdict:
    """
    Ask a verification service whether the mailbox exists.

    The service does the SMTP probe from its own IPs, which is the only reason
    this exists: the probe is the check that catches what actually bounces
    here, and this connection has no route to port 25.

    Deliberately configuration-driven rather than one function per vendor. The
    services all do the same thing and differ only in a URL and the name of a
    field, so the mapping lives in config.yaml where it can be corrected
    without a code change - and nothing here claims to have been tested against
    a live account for any particular vendor.

    Anything the mapping does not recognise becomes `lookup_failed`, never a
    retirement. An unfamiliar response shape is ignorance, not evidence, and
    the failure mode of guessing otherwise is deleting good leads in bulk.
    """
    import json
    import urllib.parse
    import urllib.request

    from config.settings import get_settings

    settings = settings or get_settings()
    config = settings.verification
    if not config.endpoint or not config.api_key:
        return Verdict(email, STATUS_ERROR, "no verification API configured")

    url = config.endpoint.format(
        email=urllib.parse.quote(email), key=urllib.parse.quote(config.api_key)
    )
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=config.timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except Exception as exc:
        return Verdict(email, STATUS_ERROR, f"verification API unreachable: {type(exc).__name__}")

    raw = _dig(payload, config.status_field)
    if raw is None:
        return Verdict(email, STATUS_ERROR, f"no {config.status_field!r} in the API response")

    value = str(raw).strip().lower()
    if value in config.deliverable_values:
        return Verdict(email, STATUS_OK, f"verification API: {value}")
    if value in config.undeliverable_values:
        return Verdict(email, STATUS_NO_MAILBOX, f"verification API: {value}")
    if value in config.catch_all_values:
        return Verdict(email, STATUS_CATCH_ALL, f"verification API: {value}")
    return Verdict(email, STATUS_ERROR, f"unmapped API verdict {value!r} - treated as unknown")


def probe_via_backend(email: str, sender: str = "", settings=None) -> Verdict:
    """
    Ask whether the mailbox exists, by whichever route is configured.

    `none` is the honest default. A machine with no path to port 25 and no API
    key cannot answer this question, and returning `lookup_failed` says so -
    which the caller already knows never to retire on.
    """
    from config.settings import get_settings

    settings = settings or get_settings()
    backend = settings.verification.backend

    if backend == "api":
        return probe_via_api(email, settings)
    if backend == "smtp":
        return probe_mailbox(email, sender or settings.email_smtp_user or "postmaster@localhost")
    return Verdict(
        email, STATUS_ERROR,
        "no mailbox-probe backend configured - set verification.backend in config.yaml",
    )


def verify(email: str) -> Verdict:
    """Syntax, then domain deliverability. Never contacts the recipient."""
    address = (email or "").strip().lower()
    if not SYNTAX.match(address):
        return Verdict(address, STATUS_BAD_SYNTAX, "not a valid address")

    domain = address.split("@", 1)[1]
    if domain in FREE_MAIL:
        return Verdict(address, STATUS_OK, "free mail provider")

    try:
        ok, detail = domain_has_mx(domain)
    except TimeoutError:
        # Transient. Reporting this as dead would retire a good address.
        return Verdict(address, STATUS_ERROR, "DNS timeout")

    return Verdict(address, STATUS_OK if ok else STATUS_NO_MX, detail)


def verify_contacts(
    limit: int = 0,
    only_unchecked: bool = True,
    probe: bool = False,
    pause: float = 1.5,
) -> dict[str, int]:
    """
    Verify addresses in the contacts table and retire the dead ones.

    Retiring clears `verified`, which is what stops `pending_contacts` from
    ever drafting to them. A lookup failure never retires anything.

    With `probe`, addresses that pass DNS are then checked against the
    recipient's own mail server. That is slower and is paced deliberately -
    hammering a server with back-to-back probes is how a prober gets blocked,
    and a blocked prober returns useless answers.
    """
    import time
    from datetime import datetime, timezone

    from agents.list_hygiene import checkpoint, record_bounce, retire
    from config.settings import get_settings

    init_db()
    settings = get_settings()
    counts: dict[str, int] = {}
    sender = settings.email_smtp_user or "postmaster@localhost"

    query = "SELECT id, email FROM contacts WHERE email IS NOT NULL AND email != ''"
    if only_unchecked:
        query += " AND verified = 1 AND retired_reason IS NULL"
    query += " ORDER BY confidence DESC"
    if limit:
        query += f" LIMIT {int(limit)}"

    retired = 0
    with get_connection() as conn:
        rows = list(conn.execute(query))
        for index, row in enumerate(rows, start=1):
            verdict = verify(row["email"])

            # Only worth asking about the mailbox if DNS already said yes.
            if probe and verdict.sendable and verdict.detail != "free mail provider":
                verdict = probe_via_backend(row["email"], sender, settings)
                time.sleep(pause)

            counts[verdict.status] = counts.get(verdict.status, 0) + 1

            # The verdict is written down either way. Recording only the
            # retirements meant a re-run had no way to tell an address it had
            # already cleared from one it had never looked at, so every run
            # re-did the whole list and none of them left a trace.
            conn.execute(
                "UPDATE contacts SET mailbox_status = ?, checked_at = ? WHERE id = ?",
                (verdict.status, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 row["id"]),
            )

            if verdict.permanently_bad:
                retire(conn, row["id"], verdict.detail, verdict.status)
                retired += 1
                # A server naming a mailbox as unknown is the same evidence a
                # bounce would have given, minus the cost of sending - so the
                # siblings at that domain learn from it too.
                if verdict.status == STATUS_NO_MAILBOX:
                    record_bounce(conn, row["email"], permanent=True)
                logger.info("Retired %s - %s", verdict.email, verdict.detail)

            if index % 25 == 0:
                logger.info("checked %d/%d", index, len(rows))

        checkpoint(conn, len(rows), retired, f"verify_agent probe={probe}")

    return counts


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check addresses can receive mail before spending a send on them.",
        epilog=(
            "Checks syntax and whether the domain accepts mail. Does NOT probe "
            "individual mailboxes - that is unreliable and is itself a way to get "
            "blocklisted. Bounces are read afterwards by agents.inbox_agent."
        ),
    )
    parser.add_argument("--email", help="Check a single address and stop.")
    parser.add_argument("--limit", type=int, default=0, help="Cap how many to check.")
    parser.add_argument(
        "--recheck", action="store_true",
        help="Re-check addresses already retired, not just live ones.",
    )
    parser.add_argument(
        "--probe", action="store_true",
        help=(
            "Also ask whether each mailbox exists, via verification.backend in "
            "config.yaml. Catches dead mailboxes at healthy domains, which DNS "
            "cannot and which is what actually bounces here. Slower, and paced."
        ),
    )
    args = parser.parse_args()

    if args.email:
        verdict = verify(args.email)
        if args.probe and verdict.sendable:
            verdict = probe_via_backend(args.email)
        print(f"{verdict.email}: {verdict.status} ({verdict.detail})")
        return

    counts = verify_contacts(
        limit=args.limit, only_unchecked=not args.recheck, probe=args.probe
    )
    total = sum(counts.values())
    print(f"\nChecked {total} address(es):")
    print(f"  deliverable : {counts.get(STATUS_OK, 0)}")
    print(f"  no mailbox  : {counts.get(STATUS_NO_MAILBOX, 0)}  (retired - server says it does not exist)")
    print(f"  no MX       : {counts.get(STATUS_NO_MX, 0)}  (retired)")
    print(f"  bad syntax  : {counts.get(STATUS_BAD_SYNTAX, 0)}  (retired)")
    print(f"  catch-all   : {counts.get(STATUS_CATCH_ALL, 0)}  (unknowable - kept)")
    print(f"  lookup fail : {counts.get(STATUS_ERROR, 0)}  (left alone - transient)")


if __name__ == "__main__":
    main()
