"""Public job-board APIs of the three big applicant-tracking systems.

All three publish a company's open roles as free, unauthenticated JSON:

* Greenhouse  https://boards-api.greenhouse.io/v1/boards/{token}/jobs
* Lever       https://api.lever.co/v0/postings/{site}
* Ashby       https://api.ashbyhq.com/posting-api/job-board/{org}

The "token" is the slug in the company's careers URL, e.g. ``stripe`` in
``https://job-boards.greenhouse.io/stripe``.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from .. import net
from ..models import JobPosting

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards"
LEVER_API = "https://api.lever.co/v0/postings"
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board"


@dataclass
class AtsRef:
    ats: str
    token: str
    job_id: str | None = None


_GH_PATH = re.compile(r"^/(?:embed/)?([A-Za-z0-9_\-]+)(?:/jobs/(\d+))?/?$")
_LEVER_PATH = re.compile(r"^/([A-Za-z0-9_.\-]+)(?:/([0-9a-f\-]{36}))?(?:/apply)?/?$")
_ASHBY_PATH = re.compile(r"^/([A-Za-z0-9_.%\-]+)(?:/([0-9a-f\-]{36}))?(?:/application)?/?$")
_ATS_URL_RE = re.compile(
    r"https?://(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/[^\s\"'<>)]+"
    r"|https?://jobs(?:\.eu)?\.lever\.co/[^\s\"'<>)]+"
    r"|https?://jobs\.ashbyhq\.com/[^\s\"'<>)]+"
)


def parse_ats_url(url: str) -> AtsRef | None:
    """Recognise a Greenhouse/Lever/Ashby careers or job URL."""
    try:
        u = urlparse(url.strip())
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    path = u.path.rstrip(".,;")
    if host.endswith("greenhouse.io") and ("boards" in host or "job-boards" in host):
        qs = parse_qs(u.query)
        if path.startswith("/embed/job_app") and "for" in qs:
            return AtsRef("greenhouse", qs["for"][0], (qs.get("token") or [None])[0])
        m = _GH_PATH.match(path)
        if m and m.group(1) not in {"embed", "v1"}:
            return AtsRef("greenhouse", m.group(1), m.group(2))
    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        m = _LEVER_PATH.match(path)
        if m:
            return AtsRef("lever", m.group(1), m.group(2))
    if host == "jobs.ashbyhq.com":
        m = _ASHBY_PATH.match(path)
        if m:
            return AtsRef("ashby", m.group(1), m.group(2))
    return None


def find_ats_refs(text: str) -> list[AtsRef]:
    """Find every ATS URL mentioned in free text/HTML (used to discover new boards)."""
    seen, out = set(), []
    for m in _ATS_URL_RE.finditer(html.unescape(text or "")):
        ref = parse_ats_url(m.group(0))
        if ref and (ref.ats, ref.token.lower()) not in seen:
            seen.add((ref.ats, ref.token.lower()))
            out.append(ref)
    return out


def apply_url_for(ats: str, token: str, job_id: str) -> str:
    """Canonical page holding the application form (what autofill navigates to)."""
    if ats == "greenhouse":
        return f"https://job-boards.greenhouse.io/{token}/jobs/{job_id}"
    if ats == "lever":
        return f"https://jobs.lever.co/{token}/{job_id}/apply"
    if ats == "ashby":
        return f"https://jobs.ashbyhq.com/{token}/{job_id}/application"
    raise ValueError(ats)


def _ts(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _remote_from_text(*parts: str | None) -> bool | None:
    blob = " ".join(p for p in parts if p).lower()
    if not blob:
        return None
    return True if "remote" in blob else None


# --- Greenhouse -------------------------------------------------------------

def fetch_greenhouse(token: str) -> tuple[str | None, list[JobPosting]]:
    data = net.get_json(f"{GREENHOUSE_API}/{token}/jobs", params={"content": "true"})
    company = None
    try:
        company = net.get_json(f"{GREENHOUSE_API}/{token}").get("name")
    except net.FetchError:
        pass
    postings = []
    for j in data.get("jobs", []):
        name = j.get("company_name") or company or token
        loc = (j.get("location") or {}).get("name")
        desc_html = html.unescape(j.get("content") or "")
        postings.append(JobPosting(
            source="greenhouse",
            external_id=f"{token}:{j['id']}",
            url=j.get("absolute_url") or apply_url_for("greenhouse", token, str(j["id"])),
            apply_url=apply_url_for("greenhouse", token, str(j["id"])),
            title=j.get("title", "").strip(),
            company_name=name,
            location=loc,
            remote=_remote_from_text(loc, j.get("title")),
            description=net.html_to_text(desc_html),
            posted_at=_ts(j.get("first_published") or j.get("updated_at")),
            ats="greenhouse", ats_token=token, ats_job_id=str(j["id"]),
            raw={"id": j["id"], "absolute_url": j.get("absolute_url"),
                 "description_html": desc_html[:50000]},
        ))
    return company, postings


def fetch_greenhouse_questions(token: str, job_id: str) -> dict:
    """The job's real application form: questions, field names, types, options."""
    return net.get_json(f"{GREENHOUSE_API}/{token}/jobs/{job_id}", params={"questions": "true"})


# --- Lever ------------------------------------------------------------------

def fetch_lever(site: str) -> tuple[str | None, list[JobPosting]]:
    data = net.get_json(f"{LEVER_API}/{site}", params={"mode": "json"})
    postings = []
    for j in data if isinstance(data, list) else []:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append(f"\n{lst.get('text', '')}\n{net.html_to_text(lst.get('content', ''))}")
        parts.append(j.get("additionalPlain") or "")
        workplace = (j.get("workplaceType") or "").lower()
        postings.append(JobPosting(
            source="lever",
            external_id=f"{site}:{j['id']}",
            url=j.get("hostedUrl") or f"https://jobs.lever.co/{site}/{j['id']}",
            apply_url=j.get("applyUrl") or apply_url_for("lever", site, j["id"]),
            title=(j.get("text") or "").strip(),
            company_name=site,  # Lever's API doesn't include the display name
            location=loc or None,
            remote=True if workplace == "remote" else _remote_from_text(loc),
            description="\n".join(parts).strip(),
            posted_at=_ts(j.get("createdAt")),
            ats="lever", ats_token=site, ats_job_id=j["id"],
            raw={"id": j["id"], "categories": cats, "workplaceType": workplace},
        ))
    return None, postings


# --- Ashby ------------------------------------------------------------------

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _ashby_id(j: dict) -> str | None:
    """Ashby's documented posting fields have no id; take the UUID from the job URL."""
    if j.get("id"):
        return str(j["id"])
    for key in ("jobUrl", "applyUrl"):
        m = _UUID_RE.search(j.get(key) or "")
        if m:
            return m.group(0)
    return None


def fetch_ashby(org: str) -> tuple[str | None, list[JobPosting]]:
    data = net.get_json(f"{ASHBY_API}/{org}", params={"includeCompensation": "true"})
    postings = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        job_id = _ashby_id(j)
        if not job_id:
            continue
        loc = j.get("location")
        if isinstance(loc, dict):
            loc = loc.get("name") or loc.get("locationName")
        postings.append(JobPosting(
            source="ashby",
            external_id=f"{org}:{job_id}",
            url=j.get("jobUrl") or f"https://jobs.ashbyhq.com/{org}/{job_id}",
            apply_url=j.get("applyUrl") or apply_url_for("ashby", org, job_id),
            title=(j.get("title") or "").strip(),
            company_name=org,
            location=loc,
            remote=True if j.get("isRemote") or (j.get("workplaceType") or "").lower() == "remote"
            else _remote_from_text(loc),
            description=j.get("descriptionPlain") or net.html_to_text(j.get("descriptionHtml", "")),
            posted_at=_ts(j.get("publishedAt")),
            ats="ashby", ats_token=org, ats_job_id=job_id,
            raw={"id": job_id, "compensation": j.get("compensation"),
                 "employmentType": j.get("employmentType")},
        ))
    return None, postings


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


def fetch_board(ats: str, token: str) -> tuple[str | None, list[JobPosting]]:
    return FETCHERS[ats](token)


def fetch_single(ref: AtsRef) -> JobPosting | None:
    """Fetch one job by its ATS reference (used for 'add job by URL')."""
    if not ref.job_id:
        return None
    _, postings = fetch_board(ref.ats, ref.token)
    for p in postings:
        if p.ats_job_id == ref.job_id:
            return p
    return None
