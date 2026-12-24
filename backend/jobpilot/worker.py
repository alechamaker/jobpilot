"""Background worker: runs queued tasks and schedules discovery.

Run with ``python -m jobpilot.worker``. Several workers may run at once; tasks
are claimed with SKIP LOCKED.
"""
from __future__ import annotations

import logging
import signal
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import db, discovery, importer, matching, repo, research, resume, submission, tailoring, tasks
from .config import get_settings

log = logging.getLogger("jobpilot.worker")

Handler = Callable[[Any, dict], Any]


def _research(conn, p):
    repo.update_company(conn, p["company_id"], research_status="queued")
    conn.commit()  # don't hold the company row lock during the crawl
    return research.research_company(conn, p["company_id"], p.get("job_id"))


HANDLERS: dict[str, Handler] = {
    "discover": lambda conn, p: discovery.discover(conn),
    "fetch_board": lambda conn, p: discovery.fetch_board_task(conn, p["board_id"]),
    "score_job": lambda conn, p: matching.score_job(conn, p["job_id"], keep_status=p.get("keep_status", False)),
    "digest_resume": lambda conn, p: resume.digest_resume(conn, p["resume_id"]),
    "research_company": _research,
    "prepare_application": lambda conn, p: tailoring.prepare_application(conn, p["job_id"]),
    "regenerate_cover_letter": lambda conn, p: tailoring.regenerate_cover_letter(conn, p["job_id"]),
    "autofill_preview": lambda conn, p: submission.preview(conn, p["job_id"]),
    "submit": lambda conn, p: submission.submit(conn, p["job_id"]),
    "import_url": lambda conn, p: importer.import_url(conn, p["url"]),
}


def _on_final_failure(conn, task: dict, error: str) -> None:
    """Leave the job in a sensible state when a task gives up."""
    p, kind = task["payload"], task["kind"]
    job_id = p.get("job_id")
    short = error.strip().splitlines()[-1][:300] if error.strip() else "unknown error"
    if kind == "prepare_application" and job_id:
        if repo.lock_job_status(conn, job_id) == "preparing":
            packet = repo.get_packet(conn, job_id)
            back = "ready" if packet and packet.get("resume_pdf") else "matched"
            repo.set_job_status(conn, job_id, back, f"Preparing failed: {short}")
        repo.notify(conn, "error", "Couldn't prepare application", short, job_id)
    elif kind == "submit" and job_id:
        if repo.lock_job_status(conn, job_id) == "submitting":
            packet = repo.get_packet(conn, job_id) or {}
            if packet.get("submit_clicked_at"):
                repo.set_job_status(conn, job_id, "submit_unknown", f"Submit interrupted after clicking: {short}")
                repo.notify(conn, "needs_manual", "Check if it went through",
                            "Submit was clicked, then the worker failed. Check your email or the "
                            "employer site before trying again. " + short, job_id)
                return
            repo.set_job_status(conn, job_id, "needs_manual", f"Submit didn't run: {short}")
        repo.notify(conn, "needs_manual", "Submission did not run", "Nothing was sent. " + short, job_id)
    elif kind == "research_company":
        repo.update_company(conn, p["company_id"], research_status="failed", research_error=short)
    elif kind == "autofill_preview" and job_id:
        repo.notify(conn, "error", "Autofill preview failed", short, job_id)
        repo.add_event(conn, job_id, "preview", f"Preview failed: {short}")
    elif kind in ("digest_resume", "import_url"):
        repo.notify(conn, "error", f"{kind.replace('_', ' ').capitalize()} failed", short, job_id)
    elif kind == "score_job" and job_id:
        repo.add_event(conn, job_id, "score", f"Scoring failed: {short}")


def run_one(handlers: dict[str, Handler] | None = None) -> bool:
    """Claim and run a single task. Returns False when the queue is empty."""
    handlers = handlers or HANDLERS
    with db.connect() as conn:
        task = tasks.claim(conn, kinds=list(handlers))
    if task is None:
        return False
    log.info("task %s %s %s", task["id"], task["kind"], task["payload"])
    try:
        with db.connect() as conn:
            result = handlers[task["kind"]](conn, task["payload"])
            tasks.complete(conn, task["id"], _jsonable(result))
    except Exception as e:
        err = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=4)}"
        log.warning("task %s failed: %s", task["id"], e)
        retryable = not isinstance(e, (PermissionError, ValueError, KeyError))
        with db.connect() as conn:
            retried = tasks.fail(conn, task["id"], err, retryable=retryable)
            if not retried:
                _on_final_failure(conn, task, f"{type(e).__name__}: {e}")
    return True


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
        return value
    return str(value)


def schedule(now: datetime | None = None) -> None:
    """Queue a discovery run when one is due, and recover stuck tasks."""
    now = now or datetime.now(timezone.utc)
    interval = timedelta(minutes=get_settings().discovery_interval_min)
    with db.connect() as conn:
        nxt = repo.get_state(conn, "next_discovery_at")
        if interval.total_seconds() > 0 and (not nxt or datetime.fromisoformat(nxt) <= now):
            tasks.enqueue(conn, "discover", {}, dedupe_key="discover")
            repo.set_state(conn, "next_discovery_at", (now + interval).isoformat())
        tasks.requeue_stale(conn)
        for t in tasks.fail_stale_submits(conn):
            job_id = t["payload"].get("job_id")
            if job_id and repo.lock_job_status(conn, job_id) == "submitting":
                # Unknown whether the click happened before the worker died: assume it may have.
                repo.set_job_status(conn, job_id, "submit_unknown", "Worker stopped mid-submit")
                repo.notify(conn, "needs_manual", "Check if it went through",
                            "The worker stopped during submission. Check your email or the employer "
                            "site before trying again.", job_id)


_stop = False


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init_pool()
    db.migrate()

    def _sig(*_):
        global _stop
        _stop = True
        log.info("stopping after current task")

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    poll = get_settings().worker_poll_s
    last_sched = 0.0
    log.info("worker started")
    while not _stop:
        if time.monotonic() - last_sched > 30:
            try:
                schedule()
            except Exception:
                log.exception("scheduler error")
            last_sched = time.monotonic()
        try:
            busy = run_one()
        except Exception:
            log.exception("worker loop error")
            busy = False
        if not busy:
            time.sleep(poll)
    db.close_pool()


if __name__ == "__main__":
    main()
