"""
Connects Playwright to a dedicated, already-logged-in Chrome window via the
Chrome DevTools Protocol (CDP) — instead of launching a fresh automated
browser with empty cookies.

Why a dedicated window with its own profile folder:
- Pointing Playwright at your everyday Chrome profile fails while that Chrome
  is running (the profile directory is locked), and forcing it risks
  corrupting live session state.
- A separate --user-data-dir avoids both problems: your normal browsing stays
  untouched and open, while automation gets its own persistent profile.
- Because that profile folder persists, you log into the job sites once and
  those sessions are reused on every later run. (Resume PDFs are built
  locally via pdflatex, so no Overleaf login is needed.)

Setup:
1. Run `python -m scripts.launch_chrome` (safe to re-run; it reuses the
   window if it's already up).
2. On first launch only, log into LinkedIn, Naukri, Indeed, and Gmail
   in that window.
3. Leave it open. Agents attach to it; they never close it.

Security note: the debug port listens on localhost only, so it isn't exposed
to the network — but any local process can attach while it's open, so don't
leave it running on a shared machine.
"""

from __future__ import annotations

from playwright.sync_api import Browser, Playwright

from config.logger import get_logger
from config.settings import get_settings

logger = get_logger(__name__)


def connect_to_chrome(playwright: Playwright) -> Browser:
    """Attach to the dedicated, already-logged-in Chrome window over CDP."""
    settings = get_settings()
    debug_url = f"http://localhost:{settings.browser.chrome_debug_port}"

    try:
        browser = playwright.chromium.connect_over_cdp(debug_url)
    except Exception as exc:
        raise RuntimeError(
            "Could not connect to Chrome over CDP at "
            f"{debug_url}. Make sure the dedicated automation Chrome window "
            "is running (see the setup steps in browser/chrome_session.py)."
        ) from exc

    logger.info("Connected to Chrome over CDP at %s", debug_url)
    return browser
