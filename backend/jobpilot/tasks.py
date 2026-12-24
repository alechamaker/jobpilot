"""A durable Postgres-backed work queue.

Workers claim tasks with ``FOR UPDATE SKIP LOCKED`` so several worker containers
can run side by side without double-processing. ``dedupe_key`` prevents the same
piece of work (e.g. "score job 42") from being queued twice while it is pending.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

# Task kinds, with default priority (lower runs first). User-initiated work
# jumps ahead of background discovery.
PRIORITY = {
    "submit": 5,
    "autofill_preview": 10,
    "prepare_application": 20,
    "research_company": 30,
    "regenerate_cover_letter": 20,
    "digest_resume": 25,
    "import_url": 25,
    "score_job": 60,
    "discover": 80,
    "fetch_board": 90,
}


def enqueue(
    conn: psycopg.Connection,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
    priority: int | None = None,
    run_after: datetime | None = None,
    max_attempts: int = 3,
) -> int | None:
    """Queue a task. Returns its id, or None if an identical task is already pending."""
    row = conn.execute(
        """INSERT INTO tasks (kind, payload, dedupe_key, priority, run_after, max_attempts)
           VALUES (%s, %s, %s, %s, coalesce(%s, now()), %s)
           ON CONFLICT (dedupe_key)
               WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'running')
           DO NOTHING RETURNING id""",
        (kind, Jsonb(payload or {}), dedupe_key,
         priority if priority is not None else PRIORITY.get(kind, 100), run_after, max_attempts),
    ).fetchone()
    return row["id"] if row else None


def claim(conn: psycopg.Connection, kinds: list[str] | None = None) -> dict | None:
    """Atomically take the next runnable task, or None."""
    kind_filter = "AND kind = ANY(%(kinds)s)" if kinds else ""
    return conn.execute(
        f"""UPDATE tasks SET status = 'running', locked_at = now(), attempts = attempts + 1,
                   updated_at = now()
            WHERE id = (
                SELECT id FROM tasks
                WHERE status = 'queued' AND run_after <= now() {kind_filter}
                ORDER BY priority, run_after, id
                FOR UPDATE SKIP LOCKED LIMIT 1)
            RETURNING *""",
        {"kinds": kinds},
    ).fetchone()


def complete(conn: psycopg.Connection, task_id: int, result: Any = None) -> None:
    conn.execute(
        "UPDATE tasks SET status = 'done', result = %s, error = NULL, locked_at = NULL,"
        " updated_at = now() WHERE id = %s",
        (Jsonb(result) if result is not None else None, task_id),
    )


def fail(conn: psycopg.Connection, task_id: int, error: str, *, retryable: bool = True) -> bool:
    """Record a failure. Returns True if the task will be retried."""
    row = conn.execute("SELECT attempts, max_attempts FROM tasks WHERE id = %s",
                       (task_id,)).fetchone()
    if row and retryable and row["attempts"] < row["max_attempts"]:
        delay = timedelta(seconds=30 * (2 ** (row["attempts"] - 1)))
        conn.execute(
            "UPDATE tasks SET status = 'queued', error = %s, locked_at = NULL,"
            " run_after = now() + %s, updated_at = now() WHERE id = %s",
            (error[:4000], delay, task_id),
        )
        return True
    conn.execute(
        "UPDATE tasks SET status = 'failed', error = %s, locked_at = NULL, updated_at = now()"
        " WHERE id = %s",
        (error[:4000], task_id),
    )
    return False


NEVER_REQUEUE = ("submit",)  # a half-finished submit may already have reached the employer


def requeue_stale(conn: psycopg.Connection, older_than: timedelta = timedelta(minutes=45)) -> int:
    """Put back tasks whose worker died mid-run (never submits; see fail_stale_submits)."""
    rows = conn.execute(
        "UPDATE tasks SET status = 'queued', locked_at = NULL, updated_at = now()"
        " WHERE status = 'running' AND locked_at < now() - %s AND kind <> ALL(%s) RETURNING id",
        (older_than, list(NEVER_REQUEUE)),
    ).fetchall()
    return len(rows)


def fail_stale_submits(conn: psycopg.Connection,
                       older_than: timedelta = timedelta(minutes=30)) -> list[dict]:
    """Mark interrupted submit tasks failed (never re-run). Returns the failed tasks."""
    return conn.execute(
        "UPDATE tasks SET status = 'failed', locked_at = NULL, updated_at = now(),"
        " error = 'worker stopped mid-submit; check the employer site before retrying'"
        " WHERE status = 'running' AND kind = 'submit' AND locked_at < now() - %s"
        " RETURNING id, kind, payload",
        (older_than,),
    ).fetchall()


def recent(conn: psycopg.Connection, limit: int = 30) -> list[dict]:
    return conn.execute(
        "SELECT id, kind, payload, status, attempts, error, created_at, updated_at"
        " FROM tasks ORDER BY updated_at DESC LIMIT %s",
        (limit,),
    ).fetchall()


def counts(conn: psycopg.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, count(*) AS n FROM tasks GROUP BY status"
    ).fetchall()
    return {r["status"]: r["n"] for r in rows}


def pending_for_job(conn: psycopg.Connection, job_id: int) -> list[dict]:
    return conn.execute(
        "SELECT id, kind, status, error FROM tasks WHERE status IN ('queued', 'running')"
        " AND (payload->>'job_id')::bigint = %s",
        (job_id,),
    ).fetchall()
