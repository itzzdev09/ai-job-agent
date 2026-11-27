"""
Shared page-level helpers over the logged-in Chrome window.

Everything that drives a real site - job discovery on LinkedIn/Naukri,
recruiter lookup, application forms - goes through here rather than calling
Playwright directly, so three things stay in one place:

- **The window is borrowed, not owned.** Agents attach to a Chrome the user
  launched and keeps open. Pages this module opens are closed again; the
  browser and its context never are. Closing the user's window mid-session
  would drop every logged-in session the whole project depends on.
- **Login is checked, never performed.** If a site logs out, the agent stops
  and says so. It does not type credentials - the user signs in themselves, in
  their own window.
- **Navigation is paced.** A short delay between page loads keeps the agent
  from hammering a site harder than a person would. This is politeness and
  rate-limiting, not concealment: the automation is running in the user's own
  logged-in browser and does nothing to disguise that.
"""

from __future__ import annotations

import random
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from config.logger import get_logger
from config.settings import get_settings

from .chrome_session import connect_to_chrome

logger = get_logger(__name__)

# Fallback pause between navigations, used only if config cannot be read. The
# real values live under `browser:` in config.yaml — see pace_delay() below.
# Job boards are not APIs; a burst of page loads is both rude and a good way to
# get rate-limited off a site the user needs.
NAVIGATION_DELAY_SECONDS = 6.0
PAGE_LOAD_TIMEOUT_MS = 45_000


def pace_delay() -> float:
    """
    How long to wait after a page load, in seconds.

    Jittered rather than fixed. A constant gap is not more polite than a varied
    one, and evenly spaced requests are a worse approximation of real use than
    uneven ones — a person reads one listing for two seconds and the next for
    twenty. The randomness is about being a well-behaved reader, not about
    hiding: nothing here disguises the automation, which runs in the user's own
    signed-in window.
    """
    try:
        browser = get_settings().browser
        base, jitter = browser.navigation_delay_seconds, browser.navigation_jitter_seconds
    except Exception:  # config unreadable — pace anyway rather than hammering
        base, jitter = NAVIGATION_DELAY_SECONDS, 0.0
    return base + random.uniform(0.0, max(0.0, jitter))


class NotLoggedInError(RuntimeError):
    """Raised when a site shows a signed-out page. The user must sign in themselves."""


class BrowserUnavailableError(RuntimeError):
    """Raised when the dedicated Chrome window isn't running."""


@dataclass(frozen=True)
class LoginCheck:
    """How to tell whether a site is showing a signed-in view."""

    name: str
    probe_url: str
    signed_out_markers: tuple[str, ...]  # URL fragments meaning "you are logged out"


LINKEDIN_LOGIN = LoginCheck(
    name="LinkedIn",
    probe_url="https://www.linkedin.com/feed/",
    signed_out_markers=("/login", "/uas/login", "/checkpoint", "/authwall"),
)
NAUKRI_LOGIN = LoginCheck(
    name="Naukri",
    probe_url="https://www.naukri.com/mnjuser/homepage",
    signed_out_markers=("/nlogin/login", "/login"),
)


# Most tabs a run may leave behind. Kept-open tabs are unbounded otherwise,
# and they are not free: every tab is several CDP targets, and past roughly a
# dozen the handshake for a *new* attach starts timing out, which bricks the
# window for every later run until someone closes tabs by hand.
MAX_KEPT_TABS = 8


def _trim_kept_tabs(context, keep: int = MAX_KEPT_TABS) -> None:
    """
    Close the oldest agent-opened tabs once too many have accumulated.

    Oldest-first: the newest tabs hold the work the user was just asked to
    review. The very first tab is never touched - it is the window itself.
    """
    try:
        pages = list(context.pages)
    except Exception:
        return
    if len(pages) <= keep:
        return

    for page in pages[1:len(pages) - keep + 1]:
        try:
            page.close()
        except Exception:
            logger.debug("Could not close an old tab")
    logger.info("Closed %d old tab(s) to keep the window responsive", len(pages) - keep)


@contextmanager
def browser_page(keep_open: bool = False) -> Iterator[Page]:
    """
    Yield a page in the user's logged-in Chrome window.

    The page is opened inside the *existing* browser context, which is what
    carries the cookies - a fresh context would be logged out of everything.

    `keep_open` leaves the tab up after the block ends. Anything that hands
    work back to the user needs it: a filled-in application form is only
    reviewable if the tab it lives in still exists, and closing it discards
    every field the agent just entered. Read-only work should leave it False so
    tabs don't accumulate across a long run.

    Kept tabs are capped at MAX_KEPT_TABS. Without the cap a long session left
    sixty-odd CDP targets behind and Playwright could no longer attach at all.
    """
    with sync_playwright() as playwright:
        try:
            browser = connect_to_chrome(playwright)
        except RuntimeError as exc:
            raise BrowserUnavailableError(
                f"{exc}\n\nStart it with:  python -m scripts.launch_chrome"
            ) from exc

        # connect_over_cdp exposes the window's own context; reusing it is what
        # makes the logged-in sessions available.
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        try:
            yield page
        finally:
            if keep_open:
                logger.info("Leaving the tab open in the Chrome window.")
                _trim_kept_tabs(context)
            else:
                try:
                    page.close()  # our page only - never the context or browser
                except Exception:
                    logger.debug("Page already closed")


def goto(page: Page, url: str, delay: float | None = None) -> bool:
    """
    Navigate, pace, and report success. Never raises on a slow or dead page.

    `delay` defaults to the jittered value from config; pass a number only to
    override it deliberately (tests pass 0 to keep the suite fast).
    """
    if delay is None:
        delay = pace_delay()
    try:
        page.goto(url, timeout=PAGE_LOAD_TIMEOUT_MS, wait_until="domcontentloaded")
    except PlaywrightTimeoutError:
        logger.warning("Timed out loading %s", url)
        return False
    except Exception as exc:
        logger.warning("Could not load %s (%s)", url, exc)
        return False

    time.sleep(delay)
    return True


def require_login(page: Page, check: LoginCheck) -> None:
    """
    Confirm a site is showing its signed-in view, or raise with instructions.

    Deliberately cannot fix the problem itself: signing in means handling the
    user's credentials, and a login wall may also be a soft block, where
    automating through it is exactly the wrong response.
    """
    if not goto(page, check.probe_url):
        raise NotLoggedInError(
            f"{check.name} did not load. Check the automation Chrome window is "
            "open and has a working connection."
        )

    current = page.url.lower()
    if any(marker in current for marker in check.signed_out_markers):
        raise NotLoggedInError(
            f"Not signed in to {check.name} (landed on {page.url}).\n"
            f"Open the automation Chrome window, sign in to {check.name} by hand, "
            "then re-run. Sessions persist, so this is a one-time step per site."
        )

    logger.info("%s session is active", check.name)


def text_of(page: Page, selectors: tuple[str, ...], default: str = "") -> str:
    """
    First non-empty text among several candidate selectors.

    Job boards rename their CSS classes without notice, so every field is read
    through a list of fallbacks - when one breaks the others usually still
    work, and discovery degrades instead of collapsing.
    """
    for selector in selectors:
        try:
            element = page.query_selector(selector)
        except Exception:
            continue
        if element is None:
            continue
        value = (element.inner_text() or "").strip()
        if value:
            return value
    return default


def scroll_to_load(page: Page, rounds: int | None = None, pause: float = 1.5) -> None:
    """
    Scroll down a few times to trigger lazy-loaded results.

    Bounded on purpose: infinite-scroll boards will keep serving pages forever,
    and a fresher's shortlist does not need the 400th result. Each round costs
    a burst of background XHRs, so `rounds` defaults to the config value —
    lowering it is one of the few genuine ways to lighten the footprint.
    """
    if rounds is None:
        try:
            rounds = get_settings().browser.scroll_rounds
        except Exception:
            rounds = 2

    for _ in range(rounds):
        try:
            page.mouse.wheel(0, 20_000)
        except Exception:
            return
        time.sleep(pause + random.uniform(0.0, 1.0))


def confirm(prompt: str, assume_yes: bool = False) -> bool:
    """
    Ask the operator to approve an action before it happens.

    The pause is the safety mechanism for anything that touches a live site or
    another person, so `assume_yes` exists only for tests and for runs the user
    has explicitly opted into via config.
    """
    if assume_yes:
        return True
    try:
        answer = input(f"{prompt} [y/N]: ").strip().lower()
    except EOFError:
        # Non-interactive run: never silently take the risky branch.
        return False
    return answer in {"y", "yes"}


def is_automation_available() -> bool:
    """True if the dedicated Chrome window is reachable right now."""
    settings = get_settings()
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", settings.browser.chrome_debug_port)) == 0
