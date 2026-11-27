"""
One-shot sanity check for local setup: confirms config loads, the database
initializes, and (optionally) Chrome is reachable over CDP.

Run with: python -m scripts.check_setup
"""

from __future__ import annotations

from config.logger import get_logger
from config.settings import get_settings
from database.db import init_db

logger = get_logger(__name__)


def main() -> None:
    settings = get_settings()
    logger.info("Config loaded OK. auto_submit=%s", settings.auto_submit)

    init_db()
    logger.info("Database ready at %s", settings.paths.database)

    # How model calls will be made matters more than whether a key exists:
    # the Claude CLI runs on a Pro subscription and needs no key at all.
    from agents.llm import describe_backend

    logger.info("Claude backend: %s", describe_backend(settings))

    missing = settings.applicant.missing_required()
    if missing:
        logger.warning(
            "Applicant profile incomplete (%s) - `apply_agent` will refuse to run "
            "until these are set under `applicant:` in config/config.yaml.",
            ", ".join(missing),
        )

    # The resume is the source of truth for who the candidate is; config is a
    # copy, and a copy that drifts puts a stale phone number into a real form.
    try:
        from agents.resume_contact import compare, load_contact

        contact = load_contact()
        drift = compare(contact, settings.applicant)
        if drift:
            logger.warning(
                "config.yaml disagrees with the resume on %s. Fix with: "
                "python -m scripts.sync_applicant --write",
                ", ".join(sorted(drift)),
            )
        else:
            logger.info("Applicant details match %s", settings.paths.resume_source.name)

        if (
            settings.email_smtp_user
            and contact.email
            and settings.email_smtp_user.strip().lower() != contact.email.strip().lower()
        ):
            logger.warning(
                "EMAIL_SMTP_USER (%s) is not the address on the resume (%s). Outreach "
                "would arrive from an address the recruiter cannot match to the CV.",
                settings.email_smtp_user, contact.email,
            )
    except FileNotFoundError as exc:
        logger.warning("Could not read the resume: %s", exc)

    if not settings.email_smtp_user or not settings.email_smtp_password:
        logger.warning(
            "EMAIL_SMTP_USER / EMAIL_SMTP_PASSWORD not set in .env - drafting works, "
            "sending does not. Gmail needs a 16-character App Password, not your "
            "account password."
        )

    try:
        from playwright.sync_api import sync_playwright

        from browser.chrome_session import connect_to_chrome

        with sync_playwright() as p:
            browser = connect_to_chrome(p)
            context = browser.contexts[0] if browser.contexts else None
            tab_count = len(context.pages) if context else 0
            logger.info("Chrome reachable over CDP - %d tab(s) open.", tab_count)
    except Exception as exc:
        logger.warning(
            "Chrome not reachable over CDP (%s). This is expected until you "
            "launch the dedicated automation window - see browser/chrome_session.py.",
            exc,
        )


if __name__ == "__main__":
    main()
