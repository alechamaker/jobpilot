"""Schema, repository helpers and the task queue."""
from datetime import timedelta

import psycopg
import pytest

from jobpilot import db, repo, tasks
from jobpilot.models import JobPosting, job_fingerprint, normalize_name

from .conftest import TEST_DB


def posting(**kw) -> JobPosting:
    base = dict(source="greenhouse", external_id="acme:1", url="https://x/1", title="Backend Engineer",
                company_name="Acme, Inc.", description="Build APIs")
    base.update(kw)
    return JobPosting(**base)


def test_migrations_are_idempotent(conn):
    assert db.migrate(conn) == []
    names = {r["table_name"] for r in conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'").fetchall()}
    assert {"jobs", "packets", "tasks", "notifications", "companies", "boards", "resumes"} <= names


def test_normalize_and_fingerprint():
    assert normalize_name("Acme, Inc.") == "acme"
    assert normalize_name("Zürich Labs GmbH") == "zurich labs"
    assert job_fingerprint("Acme Inc", "Backend Engineer (Remote)") == job_fingerprint("ACME", "backend engineer")


def test_profile_defaults_and_merge(conn):
    p = repo.get_profile(conn)
    assert p["min_score"] == 70 and p["sources"]["hn"] is True
    repo.save_profile(conn, {"full_name": "A", "sources": {"hn": False}, "junk": 1})
    p = repo.get_profile(conn)
    assert p["full_name"] == "A" and p["sources"]["hn"] is False and p["sources"]["lever"] is True
    assert "junk" not in p


def test_insert_job_dedupes_by_source_and_fingerprint(conn):
    jid, created = repo.insert_job(conn, posting())
    assert created
    assert repo.insert_job(conn, posting()) == (jid, False)
    # Same role seen through another source -> not stored twice.
    dup = posting(source="remotive", external_id="999", company_name="ACME")
    assert repo.insert_job(conn, dup) == (jid, False)
    job = repo.get_job(conn, jid)
    assert job["status"] == "new" and job["company_name"] == "Acme, Inc."
    assert [e["kind"] for e in repo.list_events(conn, jid)] == ["discovered"]


def test_status_changes_are_logged(conn):
    jid, _ = repo.insert_job(conn, posting())
    repo.set_job_status(conn, jid, "matched")
    repo.set_job_status(conn, jid, "matched")  # no-op, no duplicate event
    kinds = [e["kind"] for e in repo.list_events(conn, jid)]
    assert kinds.count("status") == 1
    with pytest.raises(ValueError):
        repo.set_job_status(conn, jid, "bogus")


def test_notifications(conn):
    jid, _ = repo.insert_job(conn, posting())
    repo.notify(conn, "new_match", "hi", "body", jid)
    assert repo.unread_count(conn) == 1
    repo.mark_job_notifications_read(conn, jid)
    assert repo.unread_count(conn) == 0


def test_board_upsert(conn):
    bid, created = repo.upsert_board(conn, "lever", "acme")
    assert created
    bid2, created2 = repo.upsert_board(conn, "lever", "acme", "Acme Corp")
    assert (bid2, created2) == (bid, False)
    assert repo.list_boards(conn)[0]["company_name"] == "Acme Corp"


def test_queue_dedupe_priority_and_retry(conn):
    a = tasks.enqueue(conn, "discover", {}, dedupe_key="discover")
    assert tasks.enqueue(conn, "discover", {}, dedupe_key="discover") is None
    b = tasks.enqueue(conn, "submit", {"job_id": 1})
    conn.commit()
    first = tasks.claim(conn)
    assert first["id"] == b  # submit outranks discover
    assert tasks.fail(conn, first["id"], "boom") is True  # retried later
    second = tasks.claim(conn)
    assert second["id"] == a
    tasks.complete(conn, a, {"ok": True})
    # The retried task isn't runnable yet (backoff).
    assert tasks.claim(conn) is None
    conn.execute("UPDATE tasks SET run_after = now() WHERE id = %s", (b,))
    again = tasks.claim(conn)
    assert again["id"] == b and again["attempts"] == 2
    tasks.fail(conn, b, "boom")
    conn.execute("UPDATE tasks SET run_after = now() WHERE id = %s", (b,))
    tasks.claim(conn)
    assert tasks.fail(conn, b, "boom") is False  # out of attempts
    assert tasks.counts(conn)["failed"] == 1
    # Once done, the same dedupe key can be queued again.
    assert tasks.enqueue(conn, "discover", {}, dedupe_key="discover") is not None


def test_non_retryable_failure(conn):
    t = tasks.enqueue(conn, "submit", {"job_id": 5}, max_attempts=1)
    tasks.claim(conn)
    assert tasks.fail(conn, t, "x") is False


def test_claim_skips_locked_rows(conn):
    tasks.enqueue(conn, "score_job", {"job_id": 1})
    tasks.enqueue(conn, "score_job", {"job_id": 2})
    conn.commit()
    with psycopg.connect(TEST_DB, row_factory=psycopg.rows.dict_row) as c1, \
            psycopg.connect(TEST_DB, row_factory=psycopg.rows.dict_row) as c2:
        t1 = tasks.claim(c1)
        t2 = tasks.claim(c2)  # c1 hasn't committed; must get the other task
        assert t1 and t2 and t1["id"] != t2["id"]
        c1.rollback()
        c2.rollback()


def test_requeue_stale(conn):
    t = tasks.enqueue(conn, "discover", {})
    tasks.claim(conn)
    conn.execute("UPDATE tasks SET locked_at = now() - interval '2 hours' WHERE id = %s", (t,))
    assert tasks.requeue_stale(conn, timedelta(minutes=30)) == 1
    assert tasks.claim(conn)["id"] == t


def test_packet_upsert_rejects_unknown_columns(conn):
    jid, _ = repo.insert_job(conn, posting())
    repo.upsert_packet(conn, jid, fields=[{"key": "email"}], cover_letter="hi")
    assert repo.get_packet(conn, jid)["cover_letter"] == "hi"
    with pytest.raises(ValueError):
        repo.upsert_packet(conn, jid, evil="x")


def test_insert_job_rejects_script_urls(conn):
    with pytest.raises(ValueError):
        repo.insert_job(conn, posting(url="javascript:alert(1)"))
    jid, _ = repo.insert_job(conn, posting(external_id="acme:2", title="Other", apply_url="javascript:x"))
    assert repo.get_job(conn, jid)["apply_url"] is None


def test_stale_submit_is_failed_not_requeued(conn):
    t = tasks.enqueue(conn, "submit", {"job_id": 1}, max_attempts=1)
    tasks.claim(conn)
    conn.execute("UPDATE tasks SET locked_at = now() - interval '2 hours' WHERE id = %s", (t,))
    assert tasks.requeue_stale(conn) == 0
    assert [r["id"] for r in tasks.fail_stale_submits(conn)] == [t]
    assert tasks.claim(conn) is None
