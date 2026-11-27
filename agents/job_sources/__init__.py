"""Job board connectors. Each source subclasses JobSource from .base."""

from .apify_source import (
    ApifyGlassdoorSource,
    ApifyIndeedSource,
    ApifyLinkedInSource,
    ApifyNaukriSource,
)
from .ashby import AshbySource
from .base import JobPosting, JobSource
from .browser_base import BrowserJobSource
from .greenhouse import GreenhouseSource
from .lever import LeverSource
from .linkedin import LinkedInSource
from .naukri import NaukriSource

__all__ = [
    "ApifyGlassdoorSource",
    "ApifyIndeedSource",
    "ApifyLinkedInSource",
    "ApifyNaukriSource",
    "AshbySource",
    "BrowserJobSource",
    "GreenhouseSource",
    "JobPosting",
    "JobSource",
    "LeverSource",
    "LinkedInSource",
    "NaukriSource",
]
