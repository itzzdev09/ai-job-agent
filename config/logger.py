"""
Shared logging setup so every agent writes to a consistent format and location.

Each run gets its own timestamped log file under logs/, plus console output,
so a full pipeline run (or a single agent run) can be audited after the fact.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from config.settings import get_settings

_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
_configured = False
_run_log_file: Path | None = None


def _configure_root_logger() -> Path:
    settings = get_settings()
    settings.paths.logs.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = settings.paths.logs / f"run_{timestamp}.log"

    root = logging.getLogger()
    root.setLevel(logging.INFO)

    formatter = logging.Formatter(_LOG_FORMAT)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root.addHandler(console_handler)

    return log_file


def get_logger(name: str) -> logging.Logger:
    """Get a module-scoped logger. Configures the shared file+console handlers on first call."""
    global _configured, _run_log_file
    if not _configured:
        _run_log_file = _configure_root_logger()
        _configured = True
    return logging.getLogger(name)
