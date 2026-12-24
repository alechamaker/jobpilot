"""Free remote-job feeds.

* Remotive  https://remotive.com/api/remote-jobs   (asks clients to poll sparingly,
            so jobpilot fetches it at most once every 6 hours)
            Remotive's terms also ask that you link back to the Remotive posting,
            which the dashboard does on every job page ("Posting").
* Arbeitnow https://www.arbeitnow.com/api/job-board-api  (300 jobs per page,
            Europe-heavy; personal use only per its terms)
"""
from __future__ import annotations

from .. import net
from ..models import JobPosting
from .ats import _ts, find_ats_refs

REMOTIVE_URL = "https://remotive.com/api/remote-jobs"
ARBEITNOW_URL = "https://www.arbeitnow.com/api/job-board-api"


def _attach_ats(p: JobPosting, *texts: str) -> JobPosting:
    """If the posting links to a Greenhouse/Lever/Ashby form, remember it."""
    for t in texts:
        for ref in find_ats_refs(t or ""):
            if ref.job_id:
                p.ats, p.ats_token, p.ats_job_id = ref.ats, ref.token, ref.job_id
                return p
    return p


def fetch_remotive(limit: int = 300) -> list[JobPosting]:
    data = net.get_json(REMOTIVE_URL, params={"limit": limit}, timeout=60)
    out = []
    for j in data.get("jobs", []):
        desc_html = j.get("description") or ""
        p = JobPosting(
            source="remotive",
            external_id=str(j["id"]),
            url=j.get("url", ""),
            apply_url=j.get("url"),
            title=(j.get("title") or "").strip(),
            company_name=(j.get("company_name") or "Unknown").strip(),
            location=j.get("candidate_required_location") or "Remote",
            remote=True,
            description=net.html_to_text(desc_html),
            posted_at=_ts(j.get("publication_date")),
            raw={"category": j.get("category"), "tags": j.get("tags"),
                 "job_type": j.get("job_type"), "salary": j.get("salary"),
                 "description_html": desc_html[:50000]},
        )
        out.append(_attach_ats(p, desc_html))
    return out


def fetch_arbeitnow(pages: int = 2) -> list[JobPosting]:
    out = []
    for page in range(1, pages + 1):
        data = net.get_json(ARBEITNOW_URL, params={"page": page})
        rows = data.get("data", [])
        for j in rows:
            desc_html = j.get("description") or ""
            p = JobPosting(
                source="arbeitnow",
                external_id=j.get("slug") or j.get("url"),
                url=j.get("url", ""),
                apply_url=j.get("url"),
                title=(j.get("title") or "").strip(),
                company_name=(j.get("company_name") or "Unknown").strip(),
                location=j.get("location"),
                remote=bool(j.get("remote")) or None,
                description=net.html_to_text(desc_html),
                posted_at=_ts(j.get("created_at")),
                raw={"tags": j.get("tags"), "job_types": j.get("job_types"),
                     "description_html": desc_html[:50000]},
            )
            out.append(_attach_ats(p, desc_html))
        if not (data.get("links") or {}).get("next") or not rows:
            break
    return out
