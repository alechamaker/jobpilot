"""Discovery: pull postings from every enabled source, store them all, queue scoring.

Every posting found is stored (status ``new`` or ``filtered``), so the
database is a full record of what the pipeline has seen, applied or not.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from . import repo, tasks
from .llm import get_llm
from .matching import prefilter, search_terms
from .models import JobPosting
from .sources import ats as ats_src
from .sources import feeds, hn

log = logging.getLogger(__name__)

REMOTIVE_MIN_INTERVAL = timedelta(hours=6)


def _company_from_token(token: str) -> str:
    return token.replace("-", " ").replace("_", " ").title()


def ingest(conn, postings: list[JobPosting], profile: dict, terms: list[str]) -> dict:
    """Store postings, pre-filter new ones, queue scoring, discover new boards."""
    stats = {"seen": len(postings), "new": 0, "queued_for_scoring": 0, "filtered": 0,
             "boards_discovered": 0}
    auto_boards = profile.get("auto_add_discovered_boards", True)
    for p in postings:
        if not p.title or not (p.url or "").lower().startswith(("http://", "https://")):
            continue
        job_id, created = repo.insert_job(conn, p)
        if auto_boards:
            refs = []
            if p.ats and p.ats_token and p.source not in ats_src.FETCHERS:
                refs.append(ats_src.AtsRef(p.ats, p.ats_token))
            refs += ats_src.find_ats_refs(str((p.raw or {}).get("description_html") or ""))
            for ref in refs:
                if not profile["sources"].get(ref.ats, True):
                    continue
                name = p.company_name if p.source not in ats_src.FETCHERS else None
                _, made = repo.upsert_board(conn, ref.ats, ref.token, name, origin="discovered")
                stats["boards_discovered"] += int(made)
        if not created:
            continue
        stats["new"] += 1
        keep, reason = prefilter(p.__dict__, profile, terms)
        if keep:
            tasks.enqueue(conn, "score_job", {"job_id": job_id}, dedupe_key=f"score:{job_id}")
            stats["queued_for_scoring"] += 1
        else:
            repo.set_job_status(conn, job_id, "filtered", f"Filtered: {reason}")
            stats["filtered"] += 1
    return stats


def fetch_board_task(conn, board_id: int) -> dict:
    board = conn.execute("SELECT * FROM boards WHERE id = %s", (board_id,)).fetchone()
    if not board or not board["enabled"]:
        return {"skipped": True}
    profile = repo.get_profile(conn)
    resume = repo.get_active_resume(conn)
    try:
        company, postings = ats_src.fetch_board(board["ats"], board["token"])
    except Exception as e:  # network/API errors are recorded on the board, not retried hard
        repo.mark_board_fetched(conn, board_id, error=str(e)[:500])
        return {"error": str(e)}
    display = board["company_name"] or company or _company_from_token(board["token"])
    for p in postings:
        if board["ats"] in ("lever", "ashby") or not p.company_name or p.company_name == board["token"]:
            p.company_name = display
    stats = ingest(conn, postings, profile, search_terms(profile, resume))
    repo.mark_board_fetched(conn, board_id, error=None, company_name=company or display)
    return stats


def _known_hn_ids(conn) -> set[str]:
    rows = conn.execute("SELECT DISTINCT raw->>'hn_id' AS id FROM jobs WHERE source = 'hn'").fetchall()
    return {r["id"] for r in rows if r["id"]}


def discover(conn) -> dict:
    """One discovery run. Board fetches are fanned out as separate tasks."""
    profile = repo.get_profile(conn)
    resume = repo.get_active_resume(conn)
    if not resume:
        return {"skipped": "upload a resume in Settings first"}
    if not resume.get("digest"):
        tasks.enqueue(conn, "digest_resume", {"resume_id": resume["id"]},
                      dedupe_key=f"digest:{resume['id']}")
        tasks.enqueue(conn, "discover", {}, dedupe_key="discover",
                      run_after=datetime.now(timezone.utc) + timedelta(minutes=2))
        return {"deferred": "resume not analysed yet"}
    terms = search_terms(profile, resume)
    src = profile["sources"]
    out: dict = {"terms": terms, "sources": {}}

    boards = [b for b in repo.list_boards(conn, enabled_only=True) if src.get(b["ats"], True)]
    for b in boards:
        tasks.enqueue(conn, "fetch_board", {"board_id": b["id"]}, dedupe_key=f"board:{b['id']}")
    out["sources"]["boards_queued"] = len(boards)

    if src.get("remotive"):
        last = repo.get_state(conn, "remotive_last_fetch")
        due = not last or datetime.fromisoformat(last) < datetime.now(timezone.utc) - REMOTIVE_MIN_INTERVAL
        if due:
            out["sources"]["remotive"] = _run_source(conn, feeds.fetch_remotive, profile, terms)
            repo.set_state(conn, "remotive_last_fetch", datetime.now(timezone.utc).isoformat())
    if src.get("arbeitnow"):
        out["sources"]["arbeitnow"] = _run_source(conn, feeds.fetch_arbeitnow, profile, terms)
    if src.get("hn") and terms:
        known = _known_hn_ids(conn)
        out["sources"]["hn"] = _run_source(
            conn, lambda: hn.fetch_hn(terms, get_llm("cheap"), skip_ids=known), profile, terms)

    repo.set_state(conn, "last_discovery", {"at": datetime.now(timezone.utc).isoformat(),
                                             "result": out})
    return out


def _run_source(conn, fn, profile, terms) -> dict:
    try:
        postings = fn()
    except Exception as e:
        log.warning("source %s failed: %s", getattr(fn, "__name__", fn), e)
        return {"error": str(e)[:300]}
    return ingest(conn, postings, profile, terms)
