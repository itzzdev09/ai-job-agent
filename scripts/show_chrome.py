"""
Bring the automation Chrome window on-screen so you can watch it - or park it
back off-screen when you're done.

`scripts.launch_chrome` opens that window at position -32000,-32000 on purpose:
parked there it stays a normal, un-occluded top-level window as far as Windows
and Chrome are concerned, so the agents keep working at full speed without it
ever needing focus. Minimizing it instead lets Windows deprioritize it and the
automation crawls - so this script moves it, it never minimizes it.

Only the window running the dedicated automation profile
(browser.user_data_dir, default "chrome-automation-profile") is touched. Your
everyday Chrome is found by a different profile path and left exactly where it
is.

    python -m scripts.show_chrome           # move it on-screen, top-left
    python -m scripts.show_chrome --hide    # park it back off-screen
    python -m scripts.show_chrome --at 200 100 --size 1600 1000

Windows only (it calls the Win32 window API through PowerShell).
"""

from __future__ import annotations

import argparse
import subprocess
import sys

from config.logger import get_logger
from config.settings import get_settings

logger = get_logger(__name__)

# PowerShell that finds every Chrome top-level window whose owning process was
# started with --user-data-dir=<profile_dir> and moves it. Restores first (in
# case it was minimized), then positions it. $args: profile_dir x y w h.
_PS = r"""
param([string]$Profile, [int]$X, [int]$Y, [int]$W, [int]$H)
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class Win {
  [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr h, int x, int y, int w, int ht, bool repaint);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
}
"@
$SW_RESTORE = 9
$hits = 0
foreach ($p in Get-Process chrome -ErrorAction SilentlyContinue) {
  if ($p.MainWindowHandle -eq 0) { continue }
  $cl = (Get-CimInstance Win32_Process -Filter "ProcessId=$($p.Id)").CommandLine
  if ($cl -notmatch [Regex]::Escape($Profile)) { continue }
  [void][Win]::ShowWindow($p.MainWindowHandle, $SW_RESTORE)
  [void][Win]::MoveWindow($p.MainWindowHandle, $X, $Y, $W, $H, $true)
  if ($X -ge 0) { [void][Win]::SetForegroundWindow($p.MainWindowHandle) }
  $hits++
}
Write-Output "moved=$hits"
"""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Show or hide the automation Chrome window.",
        epilog="Default action is to show it at 60,60. Use --hide to park it off-screen.",
    )
    parser.add_argument("--hide", action="store_true", help="Park the window off-screen instead of showing it.")
    parser.add_argument("--at", nargs=2, type=int, metavar=("X", "Y"), default=[60, 60], help="Top-left position when showing.")
    parser.add_argument("--size", nargs=2, type=int, metavar=("W", "H"), default=[1500, 950], help="Window size when showing.")
    args = parser.parse_args()

    if sys.platform != "win32":
        logger.error("This script is Windows-only.")
        sys.exit(1)

    profile_dir = get_settings().browser.user_data_dir.name

    if args.hide:
        x, y, w, h = -32000, -32000, args.size[0], args.size[1]
    else:
        x, y = args.at
        w, h = args.size

    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS,
         "-Profile", profile_dir, "-X", str(x), "-Y", str(y), "-W", str(w), "-H", str(h)],
        capture_output=True, text=True,
    )
    moved = result.stdout.strip().replace("moved=", "")
    if moved == "0" or not moved:
        logger.warning(
            "No automation Chrome window found (profile %r). Is it running? "
            "Start it with: python -m scripts.launch_chrome",
            profile_dir,
        )
        return

    where = "off-screen" if args.hide else f"{x},{y} at {w}x{h}"
    logger.info("Moved %s automation Chrome window(s) %s.", moved, where)
    if not args.hide:
        logger.info("Watch it, but don't minimize it - park it again with: python -m scripts.show_chrome --hide")


if __name__ == "__main__":
    main()
