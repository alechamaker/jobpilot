"""Cheap pre-filter, then cheap-model scoring of each new job."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from . import prompts, repo
from .llm import complete_json, get_llm

log = logging.getLogger(__name__)

_STOP = {"and", "or", "the", "a", "an", "of", "for", "in", "to", "with", "&", "-", "/"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#.]+", (text or "").lower()) if w not in _STOP}


def search_terms(profile: dict, resume: dict | None) -> list[str]:
    terms: list[str] = []
    for t in list(profile.get("target_titles") or []) + list((resume or {}).get("search_terms") or []):
        t = (t or "").strip()
        if t and t.lower() not in {x.lower() for x in terms}:
            terms.append(t)
    return terms


def prefilter(job: dict, profile: dict, terms: list[str]) -> tuple[bool, str]:
    """Cheap rules that run before any model call. Returns (keep, reason)."""
    title = job.get("title") or ""
    title_words = _words(title)

    for kw in profile.get("exclude_keywords") or []:
        if kw and re.search(rf"\b{re.escape(kw.lower())}\b", title.lower()):
            return False, f"title contains excluded keyword '{kw}'"

    keywords = [k for k in profile.get("keywords") or [] if k]
    if terms or keywords:
        term_hit = any(_words(t) and _words(t) <= title_words for t in terms)
        kw_hit = any(k.lower() in title.lower() for k in keywords)
        if not (term_hit or kw_hit):
            return False, "title doesn't match any search term or keyword"

    posted = job.get("posted_at")
    max_age = profile.get("max_job_age_days") or 0
    if posted and max_age:
        if isinstance(posted, str):
            posted = datetime.fromisoformat(posted.replace("Z", "+00:00"))
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        if posted < datetime.now(timezone.utc) - timedelta(days=int(max_age)):
            return False, f"posted more than {max_age} days ago"

    loc = (job.get("location") or "").lower()
    remote = job.get("remote")
    looks_remote = bool(remote) or "remote" in loc or "anywhere" in loc
    if profile.get("remote_only"):
        if not looks_remote and (loc or remote is False):
            return False, "not remote"
    else:
        wanted = [w.lower() for w in profile.get("locations") or [] if w]
        if wanted and loc and not looks_remote and not any(w in loc for w in wanted):
            return False, f"location '{job.get('location')}' not in your locations"
    if "remote" in (profile.get("exclude_keywords") or []) and looks_remote:
        return False, "remote excluded"
    return True, "passed pre-filter"


def score_job(conn, job_id: int, keep_status: bool = False) -> dict:
    """Score one job with the cheap model; mark it matched + notify if above threshold.

    ``keep_status`` is used for jobs you added yourself: they get a score but stay matched.
    """
    job = repo.get_job(conn, job_id)
    if not job:
        return {"skipped": "job gone"}
    if not keep_status and job["status"] not in ("new", "filtered", "scored", "matched"):
        return {"skipped": f"status {job['status']}"}
    resume = repo.get_active_resume(conn)
    if not resume or not resume.get("digest"):
        raise RuntimeError("no analysed resume yet; upload one in Settings")
    profile = repo.get_profile(conn)
    llm = get_llm("cheap")
    data = complete_json(llm, prompts.MATCH_SYSTEM,
                         prompts.match_prompt(resume["digest"], profile, job),
                         schema=prompts.MATCH_SCHEMA, max_tokens=600)
    try:
        score = max(0, min(100, int(round(float(data.get("score", 0))))))
    except (TypeError, ValueError):
        score = 0
    if data.get("dealbreakers"):
        score = min(score, 30)
    verdict = str(data.get("verdict") or "")[:500]
    detail = {k: data.get(k) for k in ("strengths", "gaps", "seniority_fit", "dealbreakers")}
    detail["model"] = llm.name
    repo.set_match(conn, job_id, score, verdict, detail)
    threshold = int(profile.get("min_score") or 70)
    if keep_status:
        return {"score": score}
    if score >= threshold:
        repo.set_job_status(conn, job_id, "matched", f"Matched with score {score}")
        repo.notify(conn, "new_match", f"New match ({score}): {job['title']} at {job['company_name']}",
                    verdict, job_id)
    else:
        repo.set_job_status(conn, job_id, "scored", f"Scored {score} (below {threshold})")
    return {"score": score}
