"""Dashboard routes, the confirm -> submit safety rules, and the worker loop."""
import pytest
from fastapi.testclient import TestClient

from jobpilot import autofill, db, repo, resume, submission, tasks, worker
from jobpilot import fields as F
from jobpilot.models import JobPosting

from .conftest import PROFILE


@pytest.fixture
def client():
    from jobpilot.web.app import create_app
    with TestClient(create_app(), base_url="http://localhost") as c:
        yield c


def make_ready_job(conn, *, flagged=False, required_empty=False, previewed=True, eid="acme:1"):
    p = JobPosting(source="greenhouse", external_id=eid, url="https://acme.com/jobs/1",
                   apply_url="https://job-boards.greenhouse.io/acme/jobs/1", title="Backend Engineer",
                   company_name="Acme", description="Go and payments", ats="greenhouse",
                   ats_token="acme", ats_job_id="1")
    jid, _ = repo.insert_job(conn, p)
    if eid != "acme:1":
        conn.execute("UPDATE jobs SET fingerprint = %s WHERE id = %s", (eid, jid))
    fs = F.standard_fields(PROFILE, needs_cover_letter=False)
    q = F.field("question_3", "Why Acme?", "textarea", value="" if required_empty else "Payments!",
                required=True, source="model")
    q["needs_review"] = flagged
    fs.append(q)
    fs.append(F.field("question_4", "Years of Go", "select", value="3-5", options=["0-2", "3-5"],
                      source="model"))
    pdf = resume.render_resume_pdf({"name": "Jane Doe", "experience": [], "skills": []})
    v = repo.upsert_packet(conn, jid, fields=fs, resume_pdf=pdf, model_info={"form_source": "test"})
    if previewed:
        repo.upsert_packet(conn, jid, bump=False, preview_version=v,
                           preview_report={"filled": [], "not_found": [], "unknown_required": [], "errors": []})
    repo.set_job_status(conn, jid, "ready")
    conn.commit()
    return jid


# --- pages ----------------------------------------------------------------------

def test_pages_render(client, conn):
    jid = make_ready_job(conn)
    repo.notify(conn, "new_match", "New match (90): Backend Engineer at Acme", "fit", jid)
    conn.commit()
    for path in ("/", "/jobs", "/jobs?status=ready", f"/jobs/{jid}", "/settings", "/notifications",
                 "/activity", "/api/health", "/api/jobs", f"/api/jobs/{jid}"):
        r = client.get(path)
        assert r.status_code == 200, path
    page = client.get(f"/jobs/{jid}").text
    assert "Everything that will be submitted" in page and "Payments!" in page and "Confirm &amp; submit" in page
    assert client.get(f"/jobs/{jid}/resume.pdf").content.startswith(b"%PDF")
    assert client.get("/api/notifications/unread").json()["count"] == 0  # opening the job read it


def test_dashboard_shows_active_applications(client, conn):
    jid = make_ready_job(conn)
    submission.mark_submitted_manually(conn, jid)
    conn.commit()
    page = client.get("/").text
    assert "Active applications" in page and f"/jobs/{jid}" in page
    assert client.get("/api/jobs?status=submitted").json()[0]["id"] == jid


def test_settings_profile_resume_and_boards(client, conn):
    r = client.post("/settings/profile", data={
        "full_name": "Jane Doe", "email": "jane@example.com", "target_titles": "backend engineer, sre",
        "min_score": "75", "cover_letter_policy": "always", "source_hn": "on", "remote_only": "on"})
    assert r.status_code == 200
    p = repo.get_profile(conn)
    assert p["target_titles"] == ["backend engineer", "sre"] and p["min_score"] == 75
    assert p["remote_only"] is True and p["sources"]["hn"] is True and p["sources"]["lever"] is False

    pdf = resume.render_resume_pdf({"name": "Jane Doe", "summary": "Backend engineer " * 10,
                                    "experience": [], "skills": []})
    r = client.post("/settings/resume", files={"file": ("cv.pdf", pdf, "application/pdf")})
    assert "Resume uploaded" in r.text
    assert repo.get_active_resume(conn)["kind"] == "pdf"
    assert "digest_resume" in {t["kind"] for t in tasks.recent(conn)}

    r = client.post("/settings/resume", files={"file": ("cv.docx", b"x", "application/octet-stream")})
    assert "Couldn" in r.text

    client.post("/settings/boards", data={"token": "https://jobs.lever.co/zeta", "company_name": "Zeta"})
    client.post("/settings/boards", data={"ats": "ashby", "token": "omega"})
    boards = {(b["ats"], b["token"]) for b in repo.list_boards(conn)}
    assert boards == {("lever", "zeta"), ("ashby", "omega")}


def test_cross_origin_posts_are_blocked(client, conn):
    jid = make_ready_job(conn)
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes"},
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes"}, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    assert repo.get_job(conn, jid)["status"] == "ready"


def test_unknown_host_header_is_rejected(conn):
    from jobpilot.web.app import create_app
    with TestClient(create_app(), base_url="http://attacker.example") as c:
        assert c.get("/").status_code == 400


def _version(conn, jid):
    return str(repo.get_packet(conn, jid)["version"])


def test_confirm_requires_checkbox_clean_fields_and_fresh_preview(client, conn):
    jid = make_ready_job(conn, flagged=True)
    v = _version(conn, jid)
    assert "Tick the box" in client.post(f"/jobs/{jid}/confirm", data={"version": v}).text
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": v})
    assert "Review and save" in r.text and repo.get_job(conn, jid)["status"] == "ready"
    # Saving the fields clears the flag on filled fields, but invalidates the preview.
    client.post(f"/jobs/{jid}/fields", data={"fk:question_3": "Because payments.", "version": v})
    f3 = next(f for f in repo.get_packet(conn, jid)["fields"] if f["key"] == "question_3")
    assert f3["value"] == "Because payments." and f3["source"] == "user" and not f3["needs_review"]
    v2 = _version(conn, jid)
    assert v2 != v
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": v2})
    assert "Run the autofill preview" in r.text
    # A preview of the current version unlocks confirmation.
    repo.upsert_packet(conn, jid, bump=False, preview_version=int(v2))
    conn.commit()
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": v2})
    assert "Confirmed" in r.text
    packet = repo.get_packet(conn, jid)
    assert repo.get_job(conn, jid)["status"] == "submitting" and packet["confirmed_version"] == int(v2)
    t = conn.execute("SELECT * FROM tasks WHERE kind = 'submit'").fetchone()
    assert t["max_attempts"] == 1 and t["payload"] == {"job_id": jid}


def test_stale_page_cannot_confirm_or_edit(client, conn):
    jid = make_ready_job(conn)
    old = _version(conn, jid)
    repo.upsert_packet(conn, jid, cover_letter="changed in the background")  # e.g. a rewrite finished
    conn.commit()
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": old})
    assert "changed since you loaded" in r.text and repo.get_job(conn, jid)["status"] == "ready"
    r = client.post(f"/jobs/{jid}/fields", data={"fk:email": "x@y.z", "version": old})
    assert "changed since you loaded" in r.text


def test_confirm_waits_for_background_work(client, conn):
    jid = make_ready_job(conn)
    tasks.enqueue(conn, "regenerate_cover_letter", {"job_id": jid})
    conn.commit()
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": _version(conn, jid)})
    assert "background work" in r.text


def test_confirm_blocks_on_required_empty(client, conn):
    jid = make_ready_job(conn, required_empty=True)
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": _version(conn, jid)})
    assert "Fill required fields first" in r.text


def test_required_file_without_pdf_counts_as_empty(client, conn):
    jid = make_ready_job(conn)
    fields = repo.get_packet(conn, jid)["fields"]
    fields.append(F.field("cover_letter", "Cover letter", "file", value="cover_letter", required=True))
    v = repo.upsert_packet(conn, jid, fields=fields)
    repo.upsert_packet(conn, jid, bump=False, preview_version=v)
    conn.commit()
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": str(v)})
    assert "Fill required fields first: Cover letter" in r.text


def test_upload_extra_file(client, conn):
    jid = make_ready_job(conn)
    fields = repo.get_packet(conn, jid)["fields"]
    fields.append(F.field("question_9", "Portfolio", "file", value="", required=True, source="user"))
    v = repo.upsert_packet(conn, jid, fields=fields)
    conn.commit()
    r = client.post(f"/jobs/{jid}/files/question_9", data={"version": str(v)},
                    files={"file": ("../../etc/work.pdf", b"%PDF-portfolio", "application/pdf")})
    assert "File attached" in r.text
    packet = repo.get_packet(conn, jid)
    f9 = next(f for f in packet["fields"] if f["key"] == "question_9")
    assert f9["value"] == "upload:question_9"
    assert repo.packet_files(conn, jid)["question_9"]["filename"] == "work.pdf"
    assert "upload:question_9" in repo.available_files(conn, jid, packet)
    assert F.missing_required(packet["fields"], repo.available_files(conn, jid, packet)) == []


def test_select_fields_only_accept_listed_options(client, conn):
    jid = make_ready_job(conn)
    client.post(f"/jobs/{jid}/fields", data={"fk:question_4": "<script>", "version": _version(conn, jid)})
    f4 = next(f for f in repo.get_packet(conn, jid)["fields"] if f["key"] == "question_4")
    assert f4["value"] == ""


def test_manual_status_transitions(client, conn):
    jid = make_ready_job(conn)
    r = client.post(f"/jobs/{jid}/status", data={"status": "offer"})
    assert "Can" in r.text and repo.get_job(conn, jid)["status"] == "ready"
    client.post(f"/jobs/{jid}/manual-submitted")
    assert repo.get_job(conn, jid)["status"] == "submitted"
    assert repo.get_packet(conn, jid)["submitted_fields"]
    client.post(f"/jobs/{jid}/status", data={"status": "interviewing"})
    assert repo.get_job(conn, jid)["status"] == "interviewing"


def test_import_by_url_is_queued(client, conn):
    client.post("/jobs/import", data={"url": "https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555"})
    t = conn.execute("SELECT kind, payload FROM tasks").fetchone()
    assert t["kind"] == "import_url"


# --- submission safety -------------------------------------------------------------

def _confirm(conn, jid):
    conn.execute("UPDATE packets SET confirmed_at = clock_timestamp(), confirmed_version = version"
                 " WHERE job_id = %s", (jid,))
    repo.set_job_status(conn, jid, "submitting")


def test_submit_refuses_without_confirmation(conn, monkeypatch):
    jid = make_ready_job(conn)
    monkeypatch.setattr(autofill, "run", lambda *a, **k: pytest.fail("browser must not start"))
    with pytest.raises(PermissionError):
        submission.submit(conn, jid)
    repo.set_job_status(conn, jid, "submitting")  # status alone isn't enough
    with pytest.raises(PermissionError):
        submission.submit(conn, jid)


def test_submit_refuses_if_packet_changed_after_confirming(conn, monkeypatch):
    jid = make_ready_job(conn)
    _confirm(conn, jid)
    repo.upsert_packet(conn, jid, cover_letter="a background task wrote this after you confirmed")
    monkeypatch.setattr(autofill, "run", lambda *a, **k: pytest.fail("browser must not start"))
    with pytest.raises(PermissionError, match="changed after"):
        submission.submit(conn, jid)


def test_submit_success(conn, monkeypatch):
    repo.save_profile(conn, PROFILE)
    jid = make_ready_job(conn)
    _confirm(conn, jid)
    seen = {}

    def fake_run(url, fields, files, *, submit, file_names=None, before_click=None):
        seen.update(url=url, submit=submit, files=files, names=file_names)
        before_click()
        return autofill.FillReport(url=url, clicked=True, submitted=True, confirmation="Thank you for applying",
                                   outcome="submitted", screenshot=b"\x89PNG")
    monkeypatch.setattr(autofill, "run", fake_run)
    submission.submit(conn, jid)
    assert seen["submit"] is True and seen["url"].startswith("https://job-boards.greenhouse.io")
    assert seen["files"]["resume"].startswith(b"%PDF") and seen["names"]["resume"] == "Jane_Doe_Resume.pdf"
    packet = repo.get_packet(conn, jid)
    assert repo.get_job(conn, jid)["status"] == "submitted"
    assert packet["submitted_at"] and packet["submit_clicked_at"] and packet["submitted_fields"]


def test_blocked_before_click_is_needs_manual(conn, monkeypatch):
    jid = make_ready_job(conn)
    _confirm(conn, jid)
    monkeypatch.setattr(autofill, "run", lambda *a, **k: autofill.FillReport(
        outcome="blocked", errors=["a CAPTCHA is showing; finish this one yourself"]))
    submission.submit(conn, jid)
    assert repo.get_job(conn, jid)["status"] == "needs_manual"
    assert "Nothing was sent" in repo.list_notifications(conn)[0]["body"]


def test_clicked_without_confirmation_is_submit_unknown(conn, monkeypatch):
    jid = make_ready_job(conn)
    _confirm(conn, jid)

    def clicked_then_crash(*a, before_click=None, **k):
        before_click()
        raise RuntimeError("browser crashed")
    monkeypatch.setattr(autofill, "run", clicked_then_crash)
    submission.submit(conn, jid)
    assert repo.get_job(conn, jid)["status"] == "submit_unknown"
    assert "Check your email" in repo.list_notifications(conn)[0]["body"]
    # It can't be re-confirmed directly: you must first say whether it went through.
    from jobpilot.models import CONFIRMABLE
    assert "submit_unknown" not in CONFIRMABLE


def test_preview_adds_unknown_required_fields(conn, monkeypatch):
    jid = make_ready_job(conn)
    monkeypatch.setattr(autofill, "run", lambda *a, **k: autofill.FillReport(
        outcome="previewed", filled=["email"], screenshot=b"\x89PNG",
        unknown_required=[{"name": "question_9", "id": "question_9", "type": "text", "label": "Pronouns *"},
                          {"name": "email", "id": "email", "type": "email", "label": "Email"}]))
    submission.preview(conn, jid)
    packet = repo.get_packet(conn, jid)
    added = [f for f in packet["fields"] if f["key"].startswith("page:")]
    assert len(added) == 1 and added[0]["label"] == "Pronouns *" and added[0]["needs_review"]
    assert packet["preview_screenshot"] is not None and F.missing_required(packet["fields"]) == ["Pronouns *"]
    assert packet["preview_version"] is None  # fields were added: preview again after filling them


def test_clean_preview_records_version(conn, monkeypatch):
    jid = make_ready_job(conn, previewed=False)
    monkeypatch.setattr(autofill, "run", lambda *a, **k: autofill.FillReport(outcome="previewed"))
    submission.preview(conn, jid)
    packet = repo.get_packet(conn, jid)
    assert packet["preview_version"] == packet["version"]


def test_preview_that_overlaps_an_edit_is_stale(conn, monkeypatch):
    jid = make_ready_job(conn, previewed=False)

    def run_while_user_edits(*a, **k):
        with db.connect() as c:  # the user saves a field while the browser is running
            fields = repo.get_packet(c, jid)["fields"]
            fields[3]["value"] = "new@example.com"
            repo.upsert_packet(c, jid, fields=fields)
        return autofill.FillReport(outcome="previewed",
                                   unknown_required=[{"name": "q9", "label": "Q9", "type": "text"}])
    monkeypatch.setattr(autofill, "run", run_while_user_edits)
    submission.preview(conn, jid)
    packet = repo.get_packet(conn, jid)
    assert packet["preview_version"] is None and packet["preview_report"]["stale"] is True
    assert packet["fields"][3]["value"] == "new@example.com"  # the user's edit survived
    assert not any(f["key"].startswith("page:") for f in packet["fields"])


# --- worker -----------------------------------------------------------------------

def test_worker_runs_and_completes_tasks(conn):
    tasks.enqueue(conn, "noop", {"x": 1})
    conn.commit()
    ran = []
    assert worker.run_one({"noop": lambda c, p: ran.append(p) or {"ok": True}}) is True
    assert ran == [{"x": 1}]
    assert worker.run_one({"noop": lambda c, p: None}) is False
    with db.connect() as c:
        assert tasks.counts(c) == {"done": 1}


def test_worker_failure_hook_resets_prepare(conn):
    jid = make_ready_job(conn)
    conn.execute("UPDATE packets SET resume_pdf = NULL WHERE job_id = %s", (jid,))
    repo.set_job_status(conn, jid, "preparing")
    tasks.enqueue(conn, "prepare_application", {"job_id": jid}, max_attempts=1)
    conn.commit()

    def boom(c, p):
        raise RuntimeError("model offline")
    worker.run_one({"prepare_application": boom})
    with db.connect() as c:
        assert repo.get_job(c, jid)["status"] == "matched"
        assert "model offline" in repo.list_notifications(c)[0]["body"]


def test_submit_failure_never_retries(conn):
    jid = make_ready_job(conn)
    repo.set_job_status(conn, jid, "submitting")
    tasks.enqueue(conn, "submit", {"job_id": jid}, max_attempts=1)
    conn.commit()
    worker.run_one({"submit": lambda c, p: submission.submit(c, p["job_id"])})
    with db.connect() as c:
        assert tasks.counts(c) == {"failed": 1}
        assert repo.get_job(c, jid)["status"] == "needs_manual"


def test_scheduler_queues_discovery(conn):
    from datetime import datetime, timezone
    from .conftest import settings_with
    settings_with(discovery_interval_min=60)
    worker.schedule(datetime.now(timezone.utc))
    worker.schedule(datetime.now(timezone.utc))  # not due again yet
    with db.connect() as c:
        assert [t["kind"] for t in tasks.recent(c)] == ["discover"]
    settings_with(discovery_interval_min=0)


# --- changing the application link ---------------------------------------------------

def test_changing_the_link_invalidates_preview_and_confirmation(client, conn):
    jid = make_ready_job(conn)
    v = _version(conn, jid)
    r = client.post(f"/jobs/{jid}/apply-url", data={"apply_url": "https://careers.acme.com/apply/123"})
    assert "Application link updated" in r.text
    job, packet = repo.get_job(conn, jid), repo.get_packet(conn, jid)
    assert job["apply_url"] == "https://careers.acme.com/apply/123"
    assert job["ats"] is None and job["ats_job_id"] is None  # no longer the Greenhouse job
    assert packet["preview_version"] is None and str(packet["version"]) != v
    # The old preview no longer counts: confirming needs a preview of the new form.
    r = client.post(f"/jobs/{jid}/confirm", data={"reviewed": "yes", "version": _version(conn, jid)})
    assert "Run the autofill preview" in r.text
    assert "changed from https://job-boards.greenhouse.io" in repo.list_events(conn, jid)[0]["message"]


def test_changing_the_link_to_an_ats_job_links_it(client, conn):
    jid = make_ready_job(conn)
    url = "https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555/apply"
    client.post(f"/jobs/{jid}/apply-url", data={"apply_url": url})
    job = repo.get_job(conn, jid)
    assert (job["ats"], job["ats_token"]) == ("lever", "zeta")


def test_link_cannot_change_mid_submit_or_after(client, conn):
    jid = make_ready_job(conn)
    for status in ("submitting", "submitted", "submit_unknown"):
        conn.execute("UPDATE jobs SET status = %s WHERE id = %s", (status, jid))
        conn.commit()
        r = client.post(f"/jobs/{jid}/apply-url", data={"apply_url": "https://evil.example/form"})
        assert "be changed while the job is" in r.text, status
    assert repo.get_job(conn, jid)["apply_url"].startswith("https://job-boards.greenhouse.io")


def test_link_must_be_http(client, conn):
    jid = make_ready_job(conn)
    for bad in ("javascript:alert(1)", "acme.com/apply", "https://"):
        r = client.post(f"/jobs/{jid}/apply-url", data={"apply_url": bad})
        assert "full http(s) link" in r.text, bad


def test_posting_links_offered_on_the_job_page(client, conn):
    p = JobPosting(source="hn", external_id="9#0", url="https://news.ycombinator.com/item?id=9",
                   apply_url="https://acme.com/", title="Backend Engineer", company_name="Acme",
                   description="x", raw={"description_html":
                   '<a href="https://acme.com/">home</a> <a href="https://acme.com/careers/42">Apply here</a>'
                   ' <a href="javascript:alert(1)">x</a>'})
    jid, _ = repo.insert_job(conn, p)
    repo.set_job_status(conn, jid, "matched")
    conn.commit()
    page = client.get(f"/jobs/{jid}").text
    assert 'value="https://acme.com/careers/42"' in page and "javascript:alert" not in page
    assert "picked out of an HN comment" in page
