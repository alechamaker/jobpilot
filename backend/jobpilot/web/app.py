"""Dashboard + JSON API (FastAPI, server-rendered Jinja templates, no JS build step)."""
from __future__ import annotations

import base64
import hmac
import re
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import db, llm, net, repo, resume, submission, tasks
from .. import fields as F
from ..config import get_settings
from ..models import (ACTIVE_STATUSES, CONFIRMABLE, MANUAL_TRANSITIONS, PIPELINE_STATUSES,
                      PREPARABLE, STATUSES)
from ..sources.ats import parse_ats_url

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))

# Background work that changes the packet; confirming waits until none is pending.
PACKET_TASKS = {"prepare_application", "autofill_preview", "regenerate_cover_letter"}
KNOWN_ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com")
MAX_UPLOAD = 10_000_000


# --- template helpers --------------------------------------------------------

def _ago(dt) -> str:
    if not dt:
        return ""
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit} ago"
    return "just now"


def _days(dt) -> int:
    if not dt:
        return 0
    return int((datetime.now(timezone.utc) - dt).total_seconds() // 86400)


def _host(url) -> str:
    return (urlparse(url or "").hostname or "").lower()


def _known_ats(url) -> bool:
    h = _host(url)
    return any(h == d or h.endswith("." + d) for d in KNOWN_ATS_HOSTS)


templates.env.filters["ago"] = _ago
templates.env.filters["host"] = _host
templates.env.filters["known_ats"] = _known_ats
templates.env.filters["days"] = _days
templates.env.globals["STATUSES"] = STATUSES


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    with db.connect() as conn:
        ctx.setdefault("unread", repo.unread_count(conn))
    ctx["msg"] = request.query_params.get("msg")
    ctx["err"] = request.query_params.get("err")
    ctx["models"] = llm.describe_models()
    return templates.TemplateResponse(request, name, ctx)


def back(url: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    """Redirect after a POST, carrying a flash message (placed before any #fragment)."""
    path, _, fragment = url.partition("#")
    sep = "&" if "?" in path else "?"
    if msg:
        path += f"{sep}msg={quote(msg)}"
    elif err:
        path += f"{sep}err={quote(err)}"
    return RedirectResponse(path + (f"#{fragment}" if fragment else ""), status_code=303)


# --- security middleware -----------------------------------------------------

class SameOriginMiddleware(BaseHTTPMiddleware):
    """Block cross-site POSTs (CSRF): a random web page must not be able to
    submit forms to your local dashboard, e.g. to confirm an application."""

    async def dispatch(self, request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("sec-fetch-site") == "cross-site":
                return Response("cross-site request blocked", status_code=403)
            origin = request.headers.get("origin")
            if origin and origin != "null":
                if urlparse(origin).netloc != request.headers.get("host"):
                    return Response("cross-origin request blocked", status_code=403)
            elif origin == "null":
                return Response("opaque-origin request blocked", status_code=403)
        return await call_next(request)


class BasicAuthMiddleware(BaseHTTPMiddleware):
    """Optional password (DASHBOARD_PASSWORD) for when the port is reachable by others."""

    def __init__(self, app, password: str):
        super().__init__(app)
        self.password = password

    async def dispatch(self, request, call_next):
        if request.url.path == "/api/health":
            return await call_next(request)
        header = request.headers.get("authorization", "")
        if header.startswith("Basic "):
            try:
                _user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                if hmac.compare_digest(pw, self.password):
                    return await call_next(request)
            except Exception:
                pass
        return Response("authentication required", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="jobpilot"'})


@asynccontextmanager
async def lifespan(_app):
    db.init_pool()
    db.migrate()
    yield
    db.close_pool()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="jobpilot", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    app.add_middleware(SameOriginMiddleware)
    if s.dashboard_password:
        app.add_middleware(BasicAuthMiddleware, password=s.dashboard_password)
    if s.allowed_hosts and "*" not in s.allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=s.allowed_hosts)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    _routes(app)
    return app


# --- routes ------------------------------------------------------------------

def _posting_links(job: dict, limit: int = 10) -> list[tuple[str, str]]:
    """(url, text) links in the posting, application-looking ones first, for one-click picking."""
    raw = job.get("raw") or {}
    html = raw.get("description_html") or ""
    links = net.extract_links(html, job.get("url") or "")
    if raw.get("company_url"):
        links.append((raw["company_url"], "company site"))
    seen, out = set(), []
    for url, text in links:
        url = url.split("#")[0]
        if not url.lower().startswith(("http://", "https://")) or url in seen or url == job.get("apply_url"):
            continue
        seen.add(url)
        out.append((url, (text or "")[:60]))

    def rank(item):
        u, t = item[0].lower(), item[1].lower()
        return (0 if _known_ats(u) else 1 if re.search(r"apply|career|jobs?\b|position|opening", u + " " + t) else 2)
    return sorted(out, key=rank)[:limit]


def _job_or_404(conn, job_id: int) -> dict:
    job = repo.get_job(conn, job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return job


def _routes(app: FastAPI) -> None:  # noqa: C901 - flat list of small handlers

    # ---- dashboard ----
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        with db.connect() as conn:
            ctx = dict(
                counts=repo.count_jobs_by_status(conn),
                active=repo.list_jobs(conn, ACTIVE_STATUSES, order="status_changed", limit=200),
                attention=repo.list_jobs(conn, ["submit_unknown", "ready", "needs_manual", "preparing",
                                                "submitting"],
                                         order="status_changed", limit=50),
                matches=repo.list_jobs(conn, ["matched"], order="score", limit=25),
                notifications=repo.list_notifications(conn, unread_only=True, limit=15),
                last_discovery=repo.get_state(conn, "last_discovery"),
                next_discovery=repo.get_state(conn, "next_discovery_at"),
                task_counts=tasks.counts(conn),
                has_resume=repo.get_active_resume(conn) is not None,
                total=sum(repo.count_jobs_by_status(conn).values()),
            )
        return render(request, "dashboard.html", **ctx)

    @app.post("/discover")
    def discover_now():
        with db.connect() as conn:
            tid = tasks.enqueue(conn, "discover", {}, dedupe_key="discover")
        return back("/", "Discovery queued" if tid else "Discovery is already queued or running")

    # ---- jobs ----
    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_list(request: Request, status: str = "", q: str = "", source: str = "",
                  page: int = 1, order: str = "recent"):
        statuses = [s for s in status.split(",") if s in STATUSES] or None
        page = max(page, 1)
        with db.connect() as conn:
            rows = repo.list_jobs(conn, statuses, q=q or None, source=source or None,
                                  limit=100, offset=(page - 1) * 100, order=order)
            counts = repo.count_jobs_by_status(conn)
        return render(request, "jobs.html", jobs=rows, status=status, q=q, source=source,
                      page=page, order=order, counts=counts)

    @app.post("/jobs/import")
    def import_job(url: str = Form(...)):
        if not url.startswith(("http://", "https://")):
            return back("/jobs", err="Paste a full http(s) URL")
        with db.connect() as conn:
            tasks.enqueue(conn, "import_url", {"url": url.strip()}, dedupe_key=f"import:{url.strip()}")
        return back("/jobs", "Import queued; the job will appear here in a moment")

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_detail(request: Request, job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            packet = repo.get_packet(conn, job_id)
            events = repo.list_events(conn, job_id)
            pending = tasks.pending_for_job(conn, job_id)
            uploads = {k: v["filename"] for k, v in repo.packet_files(conn, job_id).items()}
            files = repo.available_files(conn, job_id, packet)
            repo.mark_job_notifications_read(conn, job_id)
        missing = F.missing_required(packet["fields"], files) if packet else []
        review = [f for f in (packet or {}).get("fields", []) if f.get("needs_review")]
        busy = [t for t in pending if t["kind"] in PACKET_TASKS]
        posting_links = _posting_links(job)
        preview_current = bool(packet) and packet.get("preview_version") == packet["version"]
        return render(request, "job.html", job=job, packet=packet, events=events, pending=pending,
                      missing=missing, review=review, uploads=uploads, busy=busy,
                      preview_current=preview_current, posting_links=posting_links,
                      transitions=MANUAL_TRANSITIONS.get(job["status"], []),
                      can_prepare=job["status"] in PREPARABLE,
                      can_confirm=bool(packet) and job["status"] in CONFIRMABLE,
                      pipeline=PIPELINE_STATUSES)

    @app.post("/jobs/{job_id}/prepare")
    def prepare(job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            if job["status"] not in PREPARABLE:
                return back(f"/jobs/{job_id}", err=f"Can't prepare a job that is {job['status']}")
            packet = repo.get_packet(conn, job_id)
            if packet and packet.get("submitted_at"):
                return back(f"/jobs/{job_id}", err="This application was already submitted")
            tasks.enqueue(conn, "prepare_application", {"job_id": job_id},
                          dedupe_key=f"prepare:{job_id}", max_attempts=2)
            repo.add_event(conn, job_id, "queued", "Preparation queued")
        return back(f"/jobs/{job_id}", "Preparing: research, tailored resume, cover letter if needed, form answers")

    @app.post("/jobs/{job_id}/status")
    def set_status(job_id: int, status: str = Form(...)):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            if status not in MANUAL_TRANSITIONS.get(job["status"], []):
                return back(f"/jobs/{job_id}", err=f"Can't move from {job['status']} to {status}")
            if job["status"] == "submitting" and tasks.pending_for_job(conn, job_id):
                return back(f"/jobs/{job_id}", err="A submission is still queued or running")
            if status == "submitted":
                submission.mark_submitted_manually(conn, job_id)
            else:
                repo.set_job_status(conn, job_id, status, f"You set status to {status}")
        return back(f"/jobs/{job_id}", f"Status set to {status}")

    @app.post("/jobs/{job_id}/research")
    def research_now(job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            if not job["company_id"]:
                return back(f"/jobs/{job_id}", err="No company linked")
            repo.update_company(conn, job["company_id"], research_status="queued")
            tasks.enqueue(conn, "research_company", {"company_id": job["company_id"], "job_id": job_id},
                          dedupe_key=f"research:{job['company_id']}")
        return back(f"/jobs/{job_id}", "Company research queued")

    @app.post("/jobs/{job_id}/company-website")
    def set_website(job_id: int, website: str = Form(...)):
        website = website.strip()
        if website and not website.startswith(("http://", "https://")):
            website = "https://" + website
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            repo.update_company(conn, job["company_id"], website=website or None, website_source="user",
                                research_status="queued")
            tasks.enqueue(conn, "research_company", {"company_id": job["company_id"], "job_id": job_id},
                          dedupe_key=f"research:{job['company_id']}")
        return back(f"/jobs/{job_id}", "Website saved; re-researching")

    @app.post("/jobs/{job_id}/apply-url")
    def set_apply_url(job_id: int, apply_url: str = Form(...)):
        """Point autofill at a different application form (e.g. the model picked the wrong link)."""
        apply_url = apply_url.strip()
        if not apply_url.lower().startswith(("http://", "https://")) or not urlparse(apply_url).hostname:
            return back(f"/jobs/{job_id}#preview", err="Enter a full http(s) link to the application form")
        ref = parse_ats_url(apply_url)
        with db.connect() as conn:
            status = repo.lock_job_status(conn, job_id)
            if status is None:
                raise HTTPException(404, "job not found")
            if status not in PREPARABLE:
                return back(f"/jobs/{job_id}#preview",
                            err=f"The application link can't be changed while the job is {status.replace('_', ' ')}")
            job = repo.get_job(conn, job_id)
            if apply_url == job.get("apply_url"):
                return back(f"/jobs/{job_id}#preview", "That's already the application link")
            if ref and ref.job_id:
                ats = dict(ats=ref.ats, ats_token=ref.token, ats_job_id=ref.job_id)
            else:  # don't keep pointing the form builder at an ATS job this link isn't
                ats = dict(ats=None, ats_token=None, ats_job_id=None)
            repo.update_job(conn, job_id, apply_url=apply_url, **ats)
            if repo.get_packet(conn, job_id):
                # A preview or confirmation of the old form says nothing about this one.
                repo.upsert_packet(conn, job_id, preview_version=None, confirmed_at=None,
                                   confirmed_version=None)
            repo.add_event(conn, job_id, "edit",
                           f"Application link changed from {job.get('apply_url') or 'none'} to {apply_url}")
        msg = "Application link updated. Run the autofill preview to check the new form"
        if ref and ref.job_id and ref.ats == "greenhouse":
            msg += ". It's a Greenhouse form, so Re-prepare loads its exact questions"
        return back(f"/jobs/{job_id}#preview", msg)

    def _check_version(conn, job_id: int, form_version) -> dict | str:
        """Packet for editing, or an error message if the page is stale or not editable."""
        job = _job_or_404(conn, job_id)
        packet = repo.get_packet(conn, job_id, for_update=True)
        if not packet or job["status"] not in CONFIRMABLE:
            return "This application can only be changed while it is ready for review"
        if str(packet["version"]) != str(form_version):
            return "The application changed since you loaded this page. Reload it and try again"
        return packet

    @app.post("/jobs/{job_id}/fields")
    async def save_fields(request: Request, job_id: int):
        form = await request.form()
        with db.connect() as conn:
            packet = _check_version(conn, job_id, form.get("version"))
            if isinstance(packet, str):
                return back(f"/jobs/{job_id}#review", err=packet)
            fields = packet["fields"]
            for f in fields:
                if f["type"] == "file":
                    continue
                name = f"fk:{f['key']}"
                if f["type"] == "multiselect":
                    new = [v for v in form.getlist(name) if v in f["options"]]
                else:
                    if name not in form:
                        continue
                    new = str(form.get(name, "")).strip()
                    if f["type"] == "select" and new and new not in f["options"]:
                        new = ""
                if new != f["value"]:
                    f["value"], f["source"], f["confidence"] = new, "user", "high"
                    f["note"] = "edited by you"
                f["needs_review"] = F.is_empty(f) and f["required"]
            repo.upsert_packet(conn, job_id, fields=fields, confirmed_at=None, confirmed_version=None)
            repo.add_event(conn, job_id, "edit", "You reviewed and saved the fields")
        return back(f"/jobs/{job_id}#review", "Fields saved. Run the autofill preview again before submitting")

    @app.post("/jobs/{job_id}/files/{key}")
    async def upload_field_file(job_id: int, key: str, version: str = Form(""),
                                file: UploadFile = File(...)):
        content = await file.read()
        if not content or len(content) > MAX_UPLOAD:
            return back(f"/jobs/{job_id}#review", err="Upload a file under 10 MB")
        with db.connect() as conn:
            packet = _check_version(conn, job_id, version)
            if isinstance(packet, str):
                return back(f"/jobs/{job_id}#review", err=packet)
            fields = packet["fields"]
            target = next((f for f in fields if f["key"] == key and f["type"] == "file"), None)
            if target is None or target.get("value") in ("resume", "cover_letter"):
                return back(f"/jobs/{job_id}#review", err="That field doesn't take an upload")
            name = Path(file.filename or "upload").name[:120] or "upload"
            repo.save_packet_file(conn, job_id, key, name, content)
            target.update(value=f"upload:{key}", source="user", confidence="high",
                          needs_review=False, note=f"you uploaded {name}")
            repo.upsert_packet(conn, job_id, fields=fields, confirmed_at=None, confirmed_version=None)
            repo.add_event(conn, job_id, "edit", f"You uploaded {name} for {target['label']}")
        return back(f"/jobs/{job_id}#review", "File attached. Run the autofill preview again before submitting")

    @app.post("/jobs/{job_id}/cover-letter")
    def save_cover_letter(job_id: int, text: str = Form(...), version: str = Form("")):
        with db.connect() as conn:
            packet = _check_version(conn, job_id, version)
            if isinstance(packet, str):
                return back(f"/jobs/{job_id}#cover", err=packet)
            job = _job_or_404(conn, job_id)
            profile = repo.get_profile(conn)
            pdf = resume.render_cover_letter_pdf(text, profile, job["company_name"])
            repo.upsert_packet(conn, job_id, cover_letter=text.strip(), cover_letter_pdf=pdf,
                               confirmed_at=None, confirmed_version=None)
            repo.add_event(conn, job_id, "edit", "You edited the cover letter")
        return back(f"/jobs/{job_id}#cover", "Cover letter saved")

    @app.post("/jobs/{job_id}/cover-letter/generate")
    def generate_cover_letter(job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            if job["status"] not in CONFIRMABLE:
                return back(f"/jobs/{job_id}", err="Prepare the application first")
            tasks.enqueue(conn, "regenerate_cover_letter", {"job_id": job_id},
                          dedupe_key=f"cover:{job_id}")
        return back(f"/jobs/{job_id}", "Writing a cover letter")

    @app.post("/jobs/{job_id}/preview")
    def preview(job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            if job["status"] not in CONFIRMABLE:
                return back(f"/jobs/{job_id}", err="Prepare the application first")
            tasks.enqueue(conn, "autofill_preview", {"job_id": job_id},
                          dedupe_key=f"preview:{job_id}", max_attempts=1)
        return back(f"/jobs/{job_id}", "Autofill preview running; nothing will be submitted")

    @app.post("/jobs/{job_id}/confirm")
    def confirm(job_id: int, reviewed: str = Form(""), version: str = Form("")):
        with db.connect() as conn:
            if repo.lock_job_status(conn, job_id) is None:
                raise HTTPException(404, "job not found")
            packet = _check_version(conn, job_id, version)
            if isinstance(packet, str):
                return back(f"/jobs/{job_id}#confirm", err=packet)
            if reviewed != "yes":
                return back(f"/jobs/{job_id}#confirm", err="Tick the box to confirm you reviewed everything")
            if any(t["kind"] in PACKET_TASKS for t in tasks.pending_for_job(conn, job_id)):
                return back(f"/jobs/{job_id}#confirm", err="Wait for the background work on this job to finish")
            missing = F.missing_required(packet["fields"], repo.available_files(conn, job_id, packet))
            if missing:
                return back(f"/jobs/{job_id}#review", err="Fill required fields first: " + ", ".join(missing))
            flagged = [f["label"] for f in packet["fields"] if f.get("needs_review")]
            if flagged:
                return back(f"/jobs/{job_id}#review",
                            err="Review and save these fields first: " + ", ".join(flagged[:6]))
            if packet.get("preview_version") != packet["version"]:
                return back(f"/jobs/{job_id}#preview",
                            err="Run the autofill preview on the current fields first, and check the screenshot")
            conn.execute("UPDATE packets SET confirmed_at = clock_timestamp(), confirmed_version = version"
                         " WHERE job_id = %s", (job_id,))
            repo.set_job_status(conn, job_id, "submitting", f"You confirmed submission (version {packet['version']})")
            tasks.enqueue(conn, "submit", {"job_id": job_id}, dedupe_key=f"submit:{job_id}",
                          max_attempts=1)
        return back(f"/jobs/{job_id}", "Confirmed. Autofill is submitting now")

    @app.post("/jobs/{job_id}/manual-submitted")
    def manual_submitted(job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            if job["status"] not in ("ready", "needs_manual", "matched", "scored", "submit_unknown"):
                return back(f"/jobs/{job_id}", err=f"Job is {job['status']}")
            submission.mark_submitted_manually(conn, job_id)
        return back(f"/jobs/{job_id}", "Marked as submitted; it's now an active application")

    def _blob(job_id: int, column: str, media: str, filename: str) -> Response:
        with db.connect() as conn:
            row = conn.execute(f"SELECT {column} AS b FROM packets WHERE job_id = %s", (job_id,)).fetchone()
        if not row or row["b"] is None:
            raise HTTPException(404)
        data = row["b"] if isinstance(row["b"], (bytes, bytearray, memoryview)) else row["b"].encode()
        return Response(bytes(data), media_type=media,
                        headers={"Content-Disposition": f'inline; filename="{filename}"'})

    @app.get("/jobs/{job_id}/resume.pdf")
    def resume_pdf(job_id: int):
        return _blob(job_id, "resume_pdf", "application/pdf", f"resume-{job_id}.pdf")

    @app.get("/jobs/{job_id}/resume.typ")
    def resume_typ(job_id: int):
        return _blob(job_id, "resume_typst", "text/plain; charset=utf-8", f"resume-{job_id}.typ")

    @app.get("/jobs/{job_id}/cover_letter.pdf")
    def cover_pdf(job_id: int):
        return _blob(job_id, "cover_letter_pdf", "application/pdf", f"cover-letter-{job_id}.pdf")

    @app.get("/jobs/{job_id}/preview.png")
    def preview_png(job_id: int):
        return _blob(job_id, "preview_screenshot", "image/png", f"preview-{job_id}.png")

    @app.get("/jobs/{job_id}/submit.png")
    def submit_png(job_id: int):
        return _blob(job_id, "submit_screenshot", "image/png", f"submit-{job_id}.png")

    # ---- notifications ----
    @app.get("/notifications", response_class=HTMLResponse)
    def notifications(request: Request):
        with db.connect() as conn:
            items = repo.list_notifications(conn, limit=200)
        return render(request, "notifications.html", items=items)

    @app.post("/notifications/read-all")
    def read_all():
        with db.connect() as conn:
            repo.mark_notifications_read(conn)
        return back("/notifications", "All marked read")

    # ---- settings ----
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        with db.connect() as conn:
            ctx = dict(profile=repo.get_profile(conn), resumes=repo.list_resumes(conn),
                       active_resume=repo.get_active_resume(conn), boards=repo.list_boards(conn))
        return render(request, "settings.html", **ctx)

    @app.post("/settings/profile")
    async def save_profile(request: Request):
        form = await request.form()
        with db.connect() as conn:
            profile = repo.get_profile(conn)
            for k in ("full_name", "email", "phone", "location", "linkedin", "github", "website",
                      "current_company", "candidate_notes", "cover_letter_policy"):
                if k in form:
                    profile[k] = str(form[k]).strip()
            for k in ("target_titles", "keywords", "exclude_keywords", "locations"):
                if k in form:
                    profile[k] = [x.strip() for x in str(form[k]).replace("\n", ",").split(",") if x.strip()]
            for k in ("work_authorized", "needs_sponsorship", "remote_only", "auto_add_discovered_boards"):
                profile[k] = form.get(k) == "on"
            for k, lo, hi in (("min_score", 0, 100), ("max_job_age_days", 0, 365)):
                try:
                    profile[k] = max(lo, min(hi, int(form.get(k, profile[k]))))
                except (TypeError, ValueError):
                    pass
            if profile["cover_letter_policy"] not in ("auto", "always", "never"):
                profile["cover_letter_policy"] = "auto"
            profile["sources"] = {s: form.get(f"source_{s}") == "on" for s in profile["sources"]}
            repo.save_profile(conn, profile)
            resume_row = repo.get_active_resume(conn)
            if resume_row:  # search terms depend on preferences
                tasks.enqueue(conn, "digest_resume", {"resume_id": resume_row["id"]},
                              dedupe_key=f"digest:{resume_row['id']}")
        return back("/settings", "Settings saved")

    @app.post("/settings/resume")
    async def upload_resume(file: UploadFile = File(...)):
        content = await file.read()
        try:
            kind, text = resume.read_upload(file.filename or "resume", content)
        except Exception as e:
            return back("/settings", err=f"Couldn't read that resume: {e}")
        with db.connect() as conn:
            rid = repo.add_resume(conn, file.filename or f"resume.{kind}", kind, content, text)
            tasks.enqueue(conn, "digest_resume", {"resume_id": rid}, dedupe_key=f"digest:{rid}")
        return back("/settings", f"Resume uploaded ({kind}); analysing it now")

    @app.post("/settings/resume/{resume_id}/activate")
    def activate_resume(resume_id: int):
        with db.connect() as conn:
            repo.activate_resume(conn, resume_id)
        return back("/settings", "Resume activated")

    @app.get("/settings/resume/{resume_id}/file")
    def resume_file(resume_id: int):
        with db.connect() as conn:
            r = repo.get_resume(conn, resume_id)
        if not r:
            raise HTTPException(404)
        media = "application/pdf" if r["kind"] == "pdf" else "text/plain; charset=utf-8"
        return Response(bytes(r["content"]), media_type=media)

    @app.post("/settings/boards")
    def add_board(ats: str = Form(""), token: str = Form(...), company_name: str = Form("")):
        token = token.strip()
        ref = parse_ats_url(token) if token.startswith("http") else None
        if ref:
            ats, token = ref.ats, ref.token
        if ats not in ("greenhouse", "lever", "ashby") or not token:
            return back("/settings#boards", err="Pick the ATS and enter the board name, or paste a careers URL")
        with db.connect() as conn:
            bid, created = repo.upsert_board(conn, ats, token, company_name.strip() or None)
            tasks.enqueue(conn, "fetch_board", {"board_id": bid}, dedupe_key=f"board:{bid}")
        return back("/settings#boards", f"Added {ats}/{token}; fetching its jobs" if created
                    else f"{ats}/{token} is already in the list")

    @app.post("/settings/boards/{board_id}/toggle")
    def toggle_board(board_id: int):
        with db.connect() as conn:
            row = conn.execute("SELECT enabled FROM boards WHERE id = %s", (board_id,)).fetchone()
            if row:
                repo.set_board_enabled(conn, board_id, not row["enabled"])
        return back("/settings#boards")

    @app.post("/settings/boards/{board_id}/delete")
    def remove_board(board_id: int):
        with db.connect() as conn:
            repo.delete_board(conn, board_id)
        return back("/settings#boards", "Board removed")

    # ---- activity ----
    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request):
        with db.connect() as conn:
            return render(request, "activity.html", items=tasks.recent(conn, 100),
                          task_counts=tasks.counts(conn))

    # ---- JSON API ----
    @app.get("/api/health")
    def health():
        with db.connect() as conn:
            conn.execute("SELECT 1")
        return {"ok": True}

    @app.get("/api/notifications/unread")
    def api_unread():
        with db.connect() as conn:
            items = repo.list_notifications(conn, unread_only=True, limit=10)
            count = repo.unread_count(conn)
        return {"count": count, "items": [
            {"id": n["id"], "kind": n["kind"], "title": n["title"], "job_id": n["job_id"],
             "created_at": n["created_at"].isoformat()} for n in items]}

    @app.get("/api/jobs")
    def api_jobs(status: str = "", q: str = "", limit: int = 100):
        statuses = [s for s in status.split(",") if s in STATUSES] or None
        with db.connect() as conn:
            rows = repo.list_jobs(conn, statuses, q=q or None, limit=min(limit, 500))
        return JSONResponse(jsonable(rows))

    @app.get("/api/jobs/{job_id}/pending")
    def api_pending(job_id: int):
        with db.connect() as conn:
            items = tasks.pending_for_job(conn, job_id)
        return {"pending": len(items), "tasks": [{"kind": t["kind"], "status": t["status"]} for t in items]}

    @app.get("/api/jobs/{job_id}")
    def api_job(job_id: int):
        with db.connect() as conn:
            job = _job_or_404(conn, job_id)
            packet = repo.get_packet(conn, job_id)
        job.pop("raw", None)
        out = jsonable(job)
        if packet:
            out["packet"] = {k: v for k, v in jsonable(packet).items()
                             if not k.endswith(("_pdf", "_screenshot"))}
        return JSONResponse(out)


def jsonable(value):
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()
                if not isinstance(v, (bytes, bytearray, memoryview))}
    if isinstance(value, datetime):
        return value.isoformat()
    return value


app = create_app()
