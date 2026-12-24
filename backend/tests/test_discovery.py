"""Pre-filter, cheap-model scoring, and full discovery runs."""
from datetime import datetime, timedelta, timezone

from jobpilot import discovery, matching, repo, tasks
from jobpilot.models import JobPosting

from .conftest import PROFILE
from .test_sources import GH_JOBS

PREFS = {**PROFILE, "exclude_keywords": ["intern"], "keywords": ["golang"], "max_job_age_days": 30}
TERMS = ["backend engineer", "platform engineer"]


def job(**kw):
    base = {"title": "Senior Backend Engineer", "location": "New York, NY", "remote": None,
            "description": "", "posted_at": datetime.now(timezone.utc)}
    base.update(kw)
    return base


def test_prefilter_rules():
    assert matching.prefilter(job(), PREFS, TERMS)[0]
    # word order doesn't matter: "Software Engineer, Backend" matches "backend engineer"
    assert matching.prefilter(job(title="Software Engineer, Backend"), PREFS, TERMS)[0]
    assert matching.prefilter(job(title="Golang Developer"), PREFS, TERMS)[0]  # keyword hit
    assert not matching.prefilter(job(title="Backend Engineer Intern"), PREFS, TERMS)[0]
    assert not matching.prefilter(job(title="Marketing Manager"), PREFS, TERMS)[0]
    assert not matching.prefilter(job(location="London"), PREFS, TERMS)[0]
    assert matching.prefilter(job(location="Remote - US"), PREFS, TERMS)[0]
    assert matching.prefilter(job(location=None), PREFS, TERMS)[0]
    old = datetime.now(timezone.utc) - timedelta(days=90)
    assert not matching.prefilter(job(posted_at=old), PREFS, TERMS)[0]


def test_prefilter_remote_only():
    prefs = {**PREFS, "remote_only": True}
    assert not matching.prefilter(job(location="Austin, TX"), prefs, TERMS)[0]
    assert matching.prefilter(job(location="Anywhere"), prefs, TERMS)[0]
    assert matching.prefilter(job(remote=True, location="US"), prefs, TERMS)[0]


def _job(conn, **kw):
    p = JobPosting(source="greenhouse", external_id=kw.pop("eid", "a:1"), url="https://x",
                   title=kw.pop("title", "Backend Engineer"), company_name="Acme",
                   description="Python APIs", **kw)
    return repo.insert_job(conn, p)[0]


def test_score_job_match_notifies(conn, cheap, setup_candidate):
    jid = _job(conn)
    cheap.on(r"Score 0-100", {"score": 88, "verdict": "Strong fit", "strengths": ["Python"],
                               "gaps": [], "seniority_fit": "match", "dealbreakers": []})
    assert matching.score_job(conn, jid) == {"score": 88}
    j = repo.get_job(conn, jid)
    assert j["status"] == "matched" and j["match_detail"]["model"] == "fake:cheap"
    notes = repo.list_notifications(conn)
    assert notes[0]["kind"] == "new_match" and "88" in notes[0]["title"]


def test_score_below_threshold_and_dealbreaker(conn, cheap, setup_candidate):
    jid = _job(conn)
    cheap.on(r"Score 0-100", {"score": 95, "verdict": "x", "seniority_fit": "match",
                               "dealbreakers": ["onsite in London"]})
    matching.score_job(conn, jid)
    j = repo.get_job(conn, jid)
    assert j["match_score"] == 30 and j["status"] == "scored"
    assert repo.unread_count(conn) == 0


def test_score_garbage_is_zero(conn, cheap, setup_candidate):
    jid = _job(conn)
    cheap.on(r"Score 0-100", {"score": "lots", "verdict": "?", "seniority_fit": "unknown"})
    assert matching.score_job(conn, jid)["score"] == 0


def test_discover_end_to_end(conn, http, cheap, setup_candidate):
    repo.save_profile(conn, {**PROFILE, "sources": {"remotive": True, "arbeitnow": False, "hn": False,
                                                    "greenhouse": True, "lever": True, "ashby": True}})
    repo.upsert_board(conn, "greenhouse", "acme")
    http.add(r"boards/acme/jobs\?content=true", json_body={"jobs": GH_JOBS["jobs"] + [{
        "id": 4012, "title": "Office Manager", "absolute_url": "https://acme.com/x",
        "location": {"name": "New York"}, "content": ""}]})
    http.add(r"boards/acme$", json_body={"name": "Acme"})
    http.add(r"remotive.com", json_body={"jobs": [{
        "id": 1, "url": "https://remotive.com/1", "title": "Backend Engineer", "company_name": "Zeta",
        "candidate_required_location": "USA", "publication_date": "2026-12-10T00:00:00",
        "description": '<a href="https://jobs.ashbyhq.com/zeta">careers</a>'}]})

    out = discovery.discover(conn)
    assert out["sources"]["boards_queued"] == 1
    assert out["sources"]["remotive"]["new"] == 1
    # Remotive link to an Ashby board was followed automatically.
    assert {(b["ats"], b["token"], b["origin"]) for b in repo.list_boards(conn)} >= {("ashby", "zeta", "discovered")}

    board = conn.execute("SELECT id FROM boards WHERE token = 'acme'").fetchone()
    stats = discovery.fetch_board_task(conn, board["id"])
    assert stats["new"] == 2 and stats["filtered"] == 1 and stats["queued_for_scoring"] == 1
    statuses = {j["title"]: j["status"] for j in repo.list_jobs(conn)}
    assert statuses["Office Manager"] == "filtered"  # stored even though filtered
    assert statuses["Senior Backend Engineer"] == "new"
    queued = {t["kind"] for t in tasks.recent(conn)}
    assert {"fetch_board", "score_job"} <= queued

    # Remotive is throttled: a second run straight away doesn't call it.
    n = len(http.requests)
    out2 = discovery.discover(conn)
    assert "remotive" not in out2["sources"]
    assert not any("remotive" in str(r.url) for r in http.requests[n:])


def test_discover_without_resume_is_skipped(conn):
    assert "skipped" in discovery.discover(conn)


def test_discover_defers_until_resume_digested(conn):
    repo.add_resume(conn, "r.pdf", "pdf", b"x", "text")
    out = discovery.discover(conn)
    assert "deferred" in out
    assert {t["kind"] for t in tasks.recent(conn)} == {"digest_resume", "discover"}


def test_board_fetch_error_is_recorded(conn, http, setup_candidate):
    bid, _ = repo.upsert_board(conn, "lever", "nope")
    http.add(r"lever", status=404, json_body={"ok": False})
    assert "error" in discovery.fetch_board_task(conn, bid)
    assert "404" in repo.list_boards(conn)[0]["last_error"]
