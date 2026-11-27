"""Pytest fixtures shared across the test suite."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

import config.settings as settings_module

# Tests always run against the shipped examples, never your private config/resume.
ROOT = Path(__file__).resolve().parent.parent
settings_module.CONFIG_YAML_PATH = ROOT / "config" / "config.example.yaml"


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path):
    """Point every test at a throwaway SQLite file instead of the real database."""
    settings_module._settings = None
    base = settings_module.load_settings()
    isolated_paths = dataclasses.replace(
        base.paths, database=tmp_path / "test_job_agent.db",
        resume_source=ROOT / "examples" / "resume.tex",
    )
    settings_module._settings = dataclasses.replace(base, paths=isolated_paths)
    yield
    settings_module._settings = None
