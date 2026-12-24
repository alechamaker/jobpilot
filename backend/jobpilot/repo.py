"""Data access. Every function takes an open connection so callers control transactions."""
from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any, Iterable

import psycopg
from psycopg.types.json import Jsonb

from .models import STATUSES, JobPosting, normalize_name

Conn = psycopg.Connection

DEFAULT_PROFILE: dict[str, Any] = {
    # contact details used to fill application forms
    "full_name": "",
    "email": "",
    "phone": "",
    "location": "",
    "linkedin": "",
    "github": "",
    "website": "",
    "current_company": "",
    "work_authorized": True,
    "needs_sponsorship": False,
    # free-form facts the smart model may use to answer custom questions
    # (salary expectations, notice period, preferred pronouns, ...)
    "candidate_notes": "",
    # search preferences
    "target_titles": [],
    "keywords": [],
    "exclude_keywords": [],
    "locations": [],
    "remote_only": False,
    "min_score": 70,
    "max_job_age_days": 30,
    "cover_letter_policy": "auto",  # auto | always | never
    "sources": {
        "greenhouse": True,
        "lever": True,
        "ashby": True,
        "remotive": True,
        "arbeitnow": True,
        "hn": True,
    },
    "auto_add_discovered_boards": True,
}


# --- profile ----------------------------------------------------------------

def get_profile(conn: Conn) -> dict[str, Any]:
    row = conn.execute("SELECT data FROM profile WHERE id = 1").fetchone()
    merged = copy.deepcopy(DEFAULT_PROFILE)
    data = (row or {}).get("data") or {}
    for k, v in data.items():
        if k == "sources" and isinstance(v, dict):
            merged["sources"].update(v)
        else:
            merged[k] = v
    return merged


def save_profile(conn: Conn, data: dict[str, Any]) -> None:
    clean = {k: v for k, v in data.items() if k in DEFAULT_PROFILE}
    conn.execute(
        "UPDATE profile SET data = %s, updated_at = now() WHERE id = 1", (Jsonb(clean),)
    )


# --- resumes ----------------------------------------------------------------

def add_resume(conn: Conn, filename: str, kind: str, content: bytes, text: str) -> int:
    conn.execute("UPDATE resumes SET is_active = false WHERE is_active")
    row = conn.execute(
        "INSERT INTO resumes (filename, kind, content, text, is_active)"
        " VALUES (%s, %s, %s, %s, true) RETURNING id",
        (filename, kind, content, text),
    ).fetchone()
    return row["id"]


def get_active_resume(conn: Conn) -> dict | None:
    return conn.execute("SELECT * FROM resumes WHERE is_active").fetchone()


def get_resume(conn: Conn, resume_id: int) -> dict | None:
    return conn.execute("SELECT * FROM resumes WHERE id = %s", (resume_id,)).fetchone()


def list_resumes(conn: Conn) -> list[dict]:
    return conn.execute(
        "SELECT id, filename, kind, is_active, created_at, digest IS NOT NULL AS has_digest"
        " FROM resumes ORDER BY created_at DESC"
    ).fetchall()


def activate_resume(conn: Conn, resume_id: int) -> None:
    conn.execute("UPDATE resumes SET is_active = false WHERE is_active")
    conn.execute("UPDATE resumes SET is_active = true WHERE id = %s", (resume_id,))


def set_resume_digest(conn: Conn, resume_id: int, digest: dict, search_terms: list[str]) -> None:
    conn.execute(
        "UPDATE resumes SET digest = %s, search_terms = %s WHERE id = %s",
        (Jsonb(digest), Jsonb(search_terms), resume_id),
    )


# --- boards -----------------------------------------------------------------

def upsert_board(
    conn: Conn,
    ats: str,
    token: str,
    company_name: str | None = None,
    origin: str = "manual",
    enabled: bool = True,
) -> tuple[int, bool]:
    """Returns (board_id, created)."""
    token = token.strip()
    row = conn.execute(
        "INSERT INTO boards (ats, token, company_name, origin, enabled)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (ats, token) DO NOTHING RETURNING id",
        (ats, token, company_name, origin, enabled),
    ).fetchone()
    if row:
        return row["id"], True
    existing = conn.execute(
        "SELECT id FROM boards WHERE ats = %s AND token = %s", (ats, token)
    ).fetchone()
    if company_name:
        conn.execute(
            "UPDATE boards SET company_name = coalesce(company_name, %s) WHERE id = %s",
            (company_name, existing["id"]),
        )
    return existing["id"], False


def list_boards(conn: Conn, enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM boards"
    if enabled_only:
        sql += " WHERE enabled"
    return conn.execute(sql + " ORDER BY ats, token").fetchall()


def set_board_enabled(conn: Conn, board_id: int, enabled: bool) -> None:
    conn.execute("UPDATE boards SET enabled = %s WHERE id = %s", (enabled, board_id))


def delete_board(conn: Conn, board_id: int) -> None:
    conn.execute("DELETE FROM boards WHERE id = %s", (board_id,))


def mark_board_fetched(conn: Conn, board_id: int, error: str | None = None,
                       company_name: str | None = None) -> None:
    conn.execute(
        "UPDATE boards SET last_fetched_at = now(), last_error = %s,"
        " company_name = coalesce(company_name, %s) WHERE id = %s",
        (error, company_name, board_id),
    )


# --- companies --------------------------------------------------------------

def get_or_create_company(conn: Conn, name: str) -> dict:
    norm = normalize_name(name) or name.strip().lower()
    row = conn.execute(
        "INSERT INTO companies (name, normalized_name) VALUES (%s, %s)"
        " ON CONFLICT (normalized_name) DO NOTHING RETURNING *",
        (name.strip(), norm),
    ).fetchone()
    if row:
        return row
    return conn.execute(
        "SELECT * FROM companies WHERE normalized_name = %s", (norm,)
    ).fetchone()


def get_company(conn: Conn, company_id: int) -> dict | None:
    return conn.execute("SELECT * FROM companies WHERE id = %s", (company_id,)).fetchone()


_COMPANY_COLS = {"website", "website_source", "summary", "research_status",
                 "research_error", "researched_at"}


def update_company(conn: Conn, company_id: int, **fields: Any) -> None:
    cols = [k for k in fields if k in _COMPANY_COLS]
    if not cols:
        return
    sets = ", ".join(f"{c} = %s" for c in cols)
    vals = [Jsonb(fields[c]) if c == "summary" and fields[c] is not None else fields[c]
            for c in cols]
    conn.execute(f"UPDATE companies SET {sets} WHERE id = %s", (*vals, company_id))


# --- jobs -------------------------------------------------------------------

def find_duplicate(conn: Conn, posting: JobPosting, window_days: int = 60) -> dict | None:
    return conn.execute(
        "SELECT id, source FROM jobs WHERE fingerprint = %s"
        " AND discovered_at > now() - %s ORDER BY id LIMIT 1",
        (posting.fingerprint, timedelta(days=window_days)),
    ).fetchone()


def _http_only(url: str | None) -> str | None:
    """Links from postings end up in href attributes: allow only http(s)."""
    if url and url.strip().lower().startswith(("http://", "https://")):
        return url.strip()
    return None


def insert_job(conn: Conn, p: JobPosting, status: str = "new") -> tuple[int, bool]:
    """Store a posting. Returns (job_id, created). Existing/duplicate postings are not re-added."""
    p.url = _http_only(p.url) or ""
    p.apply_url = _http_only(p.apply_url)
    if not p.url:
        raise ValueError(f"posting {p.source}:{p.external_id} has no http(s) URL")
    existing = conn.execute(
        "SELECT id FROM jobs WHERE source = %s AND external_id = %s", (p.source, p.external_id)
    ).fetchone()
    if existing:
        return existing["id"], False
    dup = find_duplicate(conn, p)
    if dup:
        return dup["id"], False
    company = get_or_create_company(conn, p.company_name or "Unknown")
    row = conn.execute(
        """INSERT INTO jobs (source, external_id, url, apply_url, title, company_id,
               company_name, location, remote, description, posted_at, ats, ats_token,
               ats_job_id, fingerprint, status, raw)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (source, external_id) DO NOTHING RETURNING id""",
        (p.source, p.external_id, p.url, p.apply_url, p.title[:500], company["id"],
         p.company_name or "Unknown", p.location, p.remote, p.description, p.posted_at,
         p.ats, p.ats_token, p.ats_job_id, p.fingerprint, status, Jsonb(p.raw or {})),
    ).fetchone()
    if not row:  # lost a race with another worker
        again = conn.execute(
            "SELECT id FROM jobs WHERE source = %s AND external_id = %s",
            (p.source, p.external_id),
        ).fetchone()
        return again["id"], False
    add_event(conn, row["id"], "discovered", f"Found via {p.source}")
    return row["id"], True


def get_job(conn: Conn, job_id: int) -> dict | None:
    return conn.execute(
        """SELECT j.*, c.website AS company_website, c.summary AS company_summary,
                  c.research_status AS company_research_status,
                  c.research_error AS company_research_error
           FROM jobs j LEFT JOIN companies c ON c.id = j.company_id WHERE j.id = %s""",
        (job_id,),
    ).fetchone()


def list_jobs(
    conn: Conn,
    statuses: Iterable[str] | None = None,
    q: str | None = None,
    source: str | None = None,
    limit: int = 100,
    offset: int = 0,
    order: str = "recent",
) -> list[dict]:
    where, params = [], []
    if statuses:
        where.append("j.status = ANY(%s)")
        params.append(list(statuses))
    if q:
        where.append("(j.title ILIKE %s OR j.company_name ILIKE %s OR j.location ILIKE %s)")
        like = f"%{q}%"
        params += [like, like, like]
    if source:
        where.append("j.source = %s")
        params.append(source)
    order_sql = {
        "recent": "j.discovered_at DESC",
        "score": "j.match_score DESC NULLS LAST, j.discovered_at DESC",
        "status_changed": "j.status_changed_at DESC",
    }.get(order, "j.discovered_at DESC")
    sql = (
        "SELECT j.id, j.title, j.company_name, j.company_id, j.location, j.remote, j.status,"
        " j.match_score, j.match_reason, j.source, j.url, j.apply_url, j.discovered_at,"
        " j.status_changed_at, j.posted_at, j.ats,"
        " c.summary->>'one_liner' AS company_one_liner,"
        " p.submitted_at"
        " FROM jobs j LEFT JOIN companies c ON c.id = j.company_id"
        " LEFT JOIN packets p ON p.job_id = j.id"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order_sql} LIMIT %s OFFSET %s"
    return conn.execute(sql, (*params, limit, offset)).fetchall()


def count_jobs_by_status(conn: Conn) -> dict[str, int]:
    rows = conn.execute("SELECT status, count(*) AS n FROM jobs GROUP BY status").fetchall()
    out = {s: 0 for s in STATUSES}
    out.update({r["status"]: r["n"] for r in rows})
    return out


def set_job_status(conn: Conn, job_id: int, status: str, message: str | None = None) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    row = conn.execute(
        "UPDATE jobs SET status = %s, status_changed_at = now(), updated_at = now()"
        " WHERE id = %s AND status <> %s RETURNING id",
        (status, job_id, status),
    ).fetchone()
    if row:
        add_event(conn, job_id, "status", message or f"Status changed to {status}",
                  {"status": status})


def set_match(conn: Conn, job_id: int, score: int, reason: str, detail: dict) -> None:
    conn.execute(
        "UPDATE jobs SET match_score = %s, match_reason = %s, match_detail = %s,"
        " updated_at = now() WHERE id = %s",
        (score, reason, Jsonb(detail), job_id),
    )


def update_job(conn: Conn, job_id: int, **fields: Any) -> None:
    allowed = {"apply_url", "ats", "ats_token", "ats_job_id", "description", "location",
               "company_id"}
    cols = [k for k in fields if k in allowed]
    if not cols:
        return
    sets = ", ".join(f"{c} = %s" for c in cols)
    conn.execute(f"UPDATE jobs SET {sets}, updated_at = now() WHERE id = %s",
                 (*[fields[c] for c in cols], job_id))


# --- packets ----------------------------------------------------------------

_PACKET_JSON = {"fields", "resume_warnings", "model_info", "preview_report", "submit_report",
                "submitted_fields"}
_PACKET_COLS = _PACKET_JSON | {
    "resume_typst", "resume_pdf", "needs_cover_letter", "cover_letter_reason", "cover_letter",
    "cover_letter_pdf", "preview_screenshot", "preview_at", "preview_version", "confirmed_at",
    "confirmed_version", "submit_screenshot", "submitted_at", "submit_clicked_at",
}


def get_packet(conn: Conn, job_id: int, *, for_update: bool = False) -> dict | None:
    sql = "SELECT * FROM packets WHERE job_id = %s" + (" FOR UPDATE" if for_update else "")
    return conn.execute(sql, (job_id,)).fetchone()


def upsert_packet(conn: Conn, job_id: int, *, bump: bool = True, **fields: Any) -> int:
    """Write packet columns. Every content change bumps ``version`` (returned), which
    invalidates any earlier preview or confirmation of the packet."""
    cols = [k for k in fields if k in _PACKET_COLS]
    unknown = set(fields) - _PACKET_COLS
    if unknown:
        raise ValueError(f"unknown packet columns: {sorted(unknown)}")
    vals = [Jsonb(fields[c]) if c in _PACKET_JSON and fields[c] is not None else fields[c]
            for c in cols]
    conn.execute("INSERT INTO packets (job_id) VALUES (%s) ON CONFLICT DO NOTHING", (job_id,))
    sets = [f"{c} = %s" for c in cols] + ["updated_at = clock_timestamp()"]
    if bump:
        sets.append("version = version + 1")
    row = conn.execute(
        f"UPDATE packets SET {', '.join(sets)} WHERE job_id = %s RETURNING version",
        (*vals, job_id),
    ).fetchone()
    return row["version"]


def lock_job_status(conn: Conn, job_id: int) -> str | None:
    """Lock the job row for the rest of the transaction and return its status."""
    row = conn.execute("SELECT status FROM jobs WHERE id = %s FOR UPDATE", (job_id,)).fetchone()
    return row["status"] if row else None


def save_packet_file(conn: Conn, job_id: int, key: str, filename: str, content: bytes) -> None:
    conn.execute(
        "INSERT INTO packet_files (job_id, key, filename, content) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (job_id, key) DO UPDATE SET filename = excluded.filename,"
        " content = excluded.content, created_at = now()",
        (job_id, key, filename, content),
    )


def packet_files(conn: Conn, job_id: int) -> dict[str, dict]:
    rows = conn.execute("SELECT key, filename, content FROM packet_files WHERE job_id = %s",
                        (job_id,)).fetchall()
    return {r["key"]: r for r in rows}


def available_files(conn: Conn, job_id: int, packet: dict | None) -> set[str]:
    """File values that can actually be attached: resume, cover_letter, upload:<key>."""
    out = set()
    if packet and packet.get("resume_pdf"):
        out.add("resume")
    if packet and packet.get("cover_letter_pdf"):
        out.add("cover_letter")
    out |= {f"upload:{k}" for k in packet_files(conn, job_id)}
    return out


# --- events & notifications -------------------------------------------------

def add_event(conn: Conn, job_id: int, kind: str, message: str, data: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO job_events (job_id, kind, message, data) VALUES (%s, %s, %s, %s)",
        (job_id, kind, message[:2000], Jsonb(data) if data is not None else None),
    )


def list_events(conn: Conn, job_id: int) -> list[dict]:
    return conn.execute(
        "SELECT * FROM job_events WHERE job_id = %s ORDER BY created_at DESC, id DESC",
        (job_id,),
    ).fetchall()


def notify(conn: Conn, kind: str, title: str, body: str = "", job_id: int | None = None) -> int:
    row = conn.execute(
        "INSERT INTO notifications (job_id, kind, title, body) VALUES (%s, %s, %s, %s)"
        " RETURNING id",
        (job_id, kind, title[:300], body[:2000]),
    ).fetchone()
    return row["id"]


def list_notifications(conn: Conn, unread_only: bool = False, limit: int = 50) -> list[dict]:
    sql = (
        "SELECT n.*, j.title AS job_title, j.company_name, j.match_score"
        " FROM notifications n LEFT JOIN jobs j ON j.id = n.job_id"
    )
    if unread_only:
        sql += " WHERE n.read_at IS NULL"
    return conn.execute(sql + " ORDER BY n.created_at DESC LIMIT %s", (limit,)).fetchall()


def unread_count(conn: Conn) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM notifications WHERE read_at IS NULL"
    ).fetchone()["n"]


def mark_notifications_read(conn: Conn, ids: list[int] | None = None) -> None:
    if ids is None:
        conn.execute("UPDATE notifications SET read_at = now() WHERE read_at IS NULL")
    else:
        conn.execute(
            "UPDATE notifications SET read_at = now() WHERE id = ANY(%s) AND read_at IS NULL",
            (ids,),
        )


def mark_job_notifications_read(conn: Conn, job_id: int) -> None:
    conn.execute(
        "UPDATE notifications SET read_at = now() WHERE job_id = %s AND read_at IS NULL",
        (job_id,),
    )


# --- key/value state --------------------------------------------------------

def get_state(conn: Conn, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM app_state WHERE key = %s", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn: Conn, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (%s, %s)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = now()",
        (key, Jsonb(value)),
    )
