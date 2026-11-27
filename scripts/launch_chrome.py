"""
Launches the dedicated automation Chrome window with remote debugging enabled.

This window uses its own profile folder (config: browser.user_data_dir), so it
is completely separate from your everyday Chrome — your normal browsing and
profiles are untouched, and you can leave them open.

The first time you run this, log into LinkedIn, Naukri, Indeed, Gmail, and
Overleaf inside the window that opens. Those sessions persist in that profile
folder, so future runs come up already logged in.

Run with: python -m scripts.launch_chrome
"""

from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path

from config.logger import get_logger
from config.settings import get_settings

logger = get_logger(__name__)

CHROME_CANDIDATES = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe",
]


def find_chrome() -> Path | None:
    return next((path for path in CHROME_CANDIDATES if path.exists()), None)


def port_is_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    settings = get_settings()
    port = settings.browser.chrome_debug_port
    user_data_dir = settings.browser.user_data_dir

    if port_is_open(port):
        logger.info(
            "Automation Chrome is already running on port %d - reusing it. "
            "Nothing to do.",
            port,
        )
        return

    chrome = find_chrome()
    if chrome is None:
        logger.error(
            "Could not find chrome.exe in any standard location. Install Google "
            "Chrome, or add its path to CHROME_CANDIDATES in this script."
        )
        sys.exit(1)

    user_data_dir.mkdir(parents=True, exist_ok=True)

    subprocess.Popen(
        [
            str(chrome),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            # Chrome normally throttles timers/rendering and defers input in
            # any window that's minimized, occluded, or not focused - fine
            # for a human tab, fatal for an automated one that needs to keep
            # working while you use your screen for something else. These
            # three disable that throttling regardless of window state.
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            # Opened off the visible desktop rather than minimized - a
            # minimized window can still get deprioritized by the OS window
            # manager even with the flags above; parked off-screen it stays
            # a normal, unoccluded top-level window as far as Chrome and
            # Windows are concerned, so it never needs to be on top for the
            # agents to work.
            "--window-position=-32000,-32000",
            # Explicit size, not left to Chrome's last-saved window bounds.
            # Found live 12 Sep 2026: the profile had somehow saved a
            # 520x100 window, and every Naukri "Apply" click silently failed
            # for sessions afterward - Playwright kept finding the button
            # "outside the viewport" (the page renders a duplicate
            # #apply-button, one in a sticky header, and neither fits
            # reliably in a 100px-tall viewport) and every listing got
            # skipped as non-actionable with no error logged. A pinned size
            # here means a bad saved geometry can never cause that again.
            "--window-size=1400,900",
        ]
    )

    logger.info("Launched automation Chrome on port %d", port)
    logger.info("Profile folder: %s", user_data_dir)
    logger.info(
        "If this is your first run, log into LinkedIn, Naukri, Indeed, Gmail, "
        "and Overleaf in the new window. Leave it open while agents run."
    )
    logger.info(
        "Window opens off-screen (position -32000,-32000) so it runs without "
        "needing focus - drag it back on-screen any time to watch or use it "
        "manually; it'll keep working either way."
    )


if __name__ == "__main__":
    main()
