"""Plain data types shared across modules."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# --- job statuses -----------------------------------------------------------

STATUSES = [
    "new",           # discovered, not yet scored
    "filtered",      # failed the cheap keyword/location pre-filter
    "scored",        # scored by the cheap model, below your threshold
    "matched",       # scored at or above your threshold -> notification
    "dismissed",     # you said no
    "preparing",     # research + tailoring running
    "ready",         # packet ready for your review
    "submitting",    # autofill submit in progress
    "needs_manual",  # autofill stopped BEFORE clicking submit (CAPTCHA, unknown field, ...)
    "submit_unknown",  # submit was clicked (or the worker died) without a clear result
    "submitted",     # ACTIVE: applied, no response yet
    "interviewing",
    "offer",
    "rejected",
    "withdrawn",
    "no_response",   # you gave up waiting
]
ACTIVE_STATUSES = ["submitted"]
PIPELINE_STATUSES = ["matched", "preparing", "ready", "submitting", "needs_manual", "submit_unknown"]
# Statuses a fresh "Prepare application" may start from, and in which the
# packet may be edited / previewed / confirmed.
PREPARABLE = {"new", "filtered", "scored", "matched", "ready", "needs_manual"}
CONFIRMABLE = {"ready", "needs_manual"}
RESPONSE_STATUSES = ["interviewing", "offer", "rejected", "withdrawn", "no_response"]

# Statuses the user may set by hand from the dashboard, keyed by current status.
MANUAL_TRANSITIONS: dict[str, list[str]] = {
    "new": ["dismissed", "matched"],
    "filtered": ["matched", "dismissed"],
    "scored": ["matched", "dismissed"],
    "matched": ["dismissed"],
    "dismissed": ["matched"],
    "preparing": ["dismissed"],
    "ready": ["dismissed", "matched"],
    "needs_manual": ["submitted", "ready", "dismissed"],
    "submit_unknown": ["submitted", "ready", "withdrawn"],
    "submitted": ["interviewing", "rejected", "offer", "withdrawn", "no_response"],
    "interviewing": ["offer", "rejected", "withdrawn"],
    "offer": ["withdrawn"],
    "rejected": [],
    "withdrawn": [],
    "no_response": ["interviewing", "rejected"],
    "submitting": ["submit_unknown"],  # only allowed when no submit task is pending
}

ATS_KINDS = ("greenhouse", "lever", "ashby")


@dataclass
class JobPosting:
    """A job as returned by a source adapter, before it is stored."""

    source: str
    external_id: str
    url: str
    title: str
    company_name: str
    description: str = ""
    apply_url: str | None = None
    location: str | None = None
    remote: bool | None = None
    posted_at: datetime | None = None
    ats: str | None = None
    ats_token: str | None = None
    ats_job_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return job_fingerprint(self.company_name, self.title)


def normalize_name(text: str) -> str:
    """Lowercase, strip accents, punctuation and legal suffixes: 'Acme, Inc.' -> 'acme'."""
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    t = re.sub(r"[^a-z0-9 ]+", " ", t.lower())
    t = re.sub(r"\b(inc|llc|ltd|gmbh|corp|corporation|co|company|plc|sa|ag|bv|limited)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def job_fingerprint(company: str, title: str) -> str:
    title_n = re.sub(r"\(.*?\)|\[.*?\]", " ", title or "")
    return f"{normalize_name(company)}|{normalize_name(title_n)}"
