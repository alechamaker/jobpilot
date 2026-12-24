"""Preview and submit tasks around :mod:`autofill`, plus manual completion.

Safety rules enforced here (not just in the UI):

* Every packet write bumps ``packets.version``. A preview records the version
  it showed you; confirming records the version you confirmed. ``submit``
  refuses unless the job is ``submitting`` and the packet is still at exactly
  the confirmed version, so you always submit what you last saw.
* Submit tasks are queued with ``max_attempts=1`` and an interrupted submit is
  never re-run.
* Just before the submit button is pressed, ``submit_clicked_at`` is written
  and committed on a separate connection. If anything goes wrong after that,
  the job goes to ``submit_unknown`` (it may have gone through), never back to
  a state where you'd be invited to submit again without a warning.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from . import autofill, db, repo
from . import fields as F
from .models import CONFIRMABLE, normalize_name


def _file_names(profile: dict, uploads: dict[str, dict]) -> dict[str, str]:
    base = re.sub(r"[^A-Za-z0-9]+", "_", profile.get("full_name") or "").strip("_") or "Candidate"
    names = {"resume": f"{base}_Resume.pdf", "cover_letter": f"{base}_Cover_Letter.pdf"}
    names.update({f"upload:{k}": v["filename"] for k, v in uploads.items()})
    return names


def target_url(job: dict) -> str:
    url = job.get("apply_url") or job.get("url")
    if not url:
        raise RuntimeError("this job has no application URL; set one on the job page")
    return url


def _files(packet: dict, uploads: dict[str, dict]) -> dict[str, bytes]:
    out = {"resume": bytes(packet["resume_pdf"]) if packet.get("resume_pdf") else b"",
           "cover_letter": bytes(packet["cover_letter_pdf"]) if packet.get("cover_letter_pdf") else b""}
    out.update({f"upload:{k}": bytes(v["content"]) for k, v in uploads.items()})
    return out


def _merge_unknown_required(fields: list[dict], unknown: list[dict]) -> int:
    """Add required fields found on the page (but not in the packet) so you can fill them."""
    have_names = {(f.get("selector") or {}).get("name") for f in fields} | \
                 {(f.get("selector") or {}).get("id") for f in fields}
    have_labels = {normalize_name(f["label"]) for f in fields}
    added = 0
    for u in unknown:
        if (u.get("name") and u["name"] in have_names) or (u.get("id") and u["id"] in have_names) \
                or normalize_name(u.get("label", "")) in have_labels:
            continue
        key = f"page:{u.get('name') or u.get('id') or normalize_name(u.get('label', ''))}"
        utype = u.get("type") or "text"
        ftype = utype if utype in ("file", "select", "multiselect", "textarea", "checkbox") else "text"
        options = [o for o in (u.get("options") or []) if o]
        if ftype in ("select", "multiselect") and not options:
            ftype = "text"
        fd = F.field(key, u.get("label") or key, ftype, value=[] if ftype == "multiselect" else "",
                     required=True, source="user", options=options,
                     selector={k: u[k] for k in ("name", "id") if u.get(k)},
                     note="found on the form during preview; fill it in", confidence="low")
        fd["needs_review"] = True
        fd["exact_form"] = True
        fields.append(fd)
        added += 1
    return added


def preview(conn, job_id: int) -> dict:
    job, packet = repo.get_job(conn, job_id), repo.get_packet(conn, job_id)
    if not job or not packet or job["status"] not in CONFIRMABLE:
        return {"skipped": "nothing to preview"}
    seen_version = packet["version"]
    uploads = repo.packet_files(conn, job_id)
    profile = repo.get_profile(conn)
    conn.commit()  # hold no transaction open during the browser run

    report = autofill.run(target_url(job), packet["fields"], _files(packet, uploads), submit=False,
                          file_names=_file_names(profile, uploads))

    status = repo.lock_job_status(conn, job_id)
    current = repo.get_packet(conn, job_id, for_update=True)
    if status not in CONFIRMABLE or current is None:
        return {"discarded": f"job became {status} during the preview"}
    stale = current["version"] != seen_version
    fields = current["fields"]
    added = 0 if stale else _merge_unknown_required(fields, report.unknown_required)
    preview_report = report.to_json() | {"version": seen_version, "stale": stale}
    if stale:
        repo.upsert_packet(conn, job_id, bump=False, preview_screenshot=report.screenshot,
                           preview_report=preview_report, preview_at=datetime.now(timezone.utc))
        msg = "Autofill preview finished, but the fields changed while it ran; run it again"
    else:
        version = repo.upsert_packet(conn, job_id, bump=added > 0, fields=fields,
                                     preview_screenshot=report.screenshot,
                                     preview_report=preview_report,
                                     preview_at=datetime.now(timezone.utc))
        clean = added == 0 and not report.errors
        repo.upsert_packet(conn, job_id, bump=False, preview_version=version if clean else None)
        msg = f"Autofill preview: filled {len(report.filled)} field(s)"
        if added:
            msg += f"; {added} extra required field(s) found on the form. Fill them in, then preview again"
        elif report.errors:
            msg += f"; {len(report.errors)} field(s) didn't fill. Fix them, then preview again"
    repo.add_event(conn, job_id, "preview", msg, preview_report)
    repo.notify(conn, "preview", f"Preview ready: {job['title']} at {job['company_name']}", msg, job_id)
    return {"filled": len(report.filled), "added_fields": added, "stale": stale}


def _record_click(job_id: int) -> None:
    """Committed on its own connection so it survives a crash mid-submit."""
    with db.connect() as c:
        c.execute("UPDATE packets SET submit_clicked_at = clock_timestamp() WHERE job_id = %s",
                  (job_id,))


def submit(conn, job_id: int) -> dict:
    job, packet = repo.get_job(conn, job_id), repo.get_packet(conn, job_id)
    if not job or not packet:
        return {"skipped": "no packet"}
    if job["status"] != "submitting" or packet.get("confirmed_version") is None:
        raise PermissionError("refusing to submit: application was not confirmed on the dashboard")
    if packet["version"] != packet["confirmed_version"]:
        raise PermissionError("refusing to submit: packet changed after you confirmed it")
    if packet.get("submitted_at"):
        raise PermissionError("refusing to submit: already submitted")
    uploads = repo.packet_files(conn, job_id)
    missing = F.missing_required(packet["fields"], repo.available_files(conn, job_id, packet))
    if missing:
        raise PermissionError("required fields are empty: " + ", ".join(missing))
    profile = repo.get_profile(conn)
    conn.commit()  # hold no transaction open during the browser run

    clicked = {"yes": False}

    def before_click():
        _record_click(job_id)
        clicked["yes"] = True

    try:
        report = autofill.run(target_url(job), packet["fields"], _files(packet, uploads), submit=True,
                              file_names=_file_names(profile, uploads), before_click=before_click)
    except Exception as e:
        report = autofill.FillReport(url=target_url(job), clicked=clicked["yes"],
                                     outcome="unknown" if clicked["yes"] else "blocked",
                                     errors=[f"browser error: {str(e)[:300]}"])
    report.clicked = report.clicked or clicked["yes"]

    repo.lock_job_status(conn, job_id)
    now = datetime.now(timezone.utc)
    conn.execute(  # bookkeeping only: doesn't bump the version
        "UPDATE packets SET submit_screenshot = %s, submit_report = %s,"
        " submitted_at = %s, submitted_fields = %s WHERE job_id = %s",
        (report.screenshot, Jsonb(report.to_json()), now if report.submitted else None,
         Jsonb(packet["fields"]) if report.submitted else None, job_id))
    reason = "; ".join(report.errors) or "unknown"
    if report.submitted:
        repo.set_job_status(conn, job_id, "submitted", f"Submitted by autofill ({report.confirmation})")
        repo.notify(conn, "submitted", f"Submitted: {job['title']} at {job['company_name']}",
                    "The application went through. It now shows under Active applications.", job_id)
    elif report.clicked:
        repo.set_job_status(conn, job_id, "submit_unknown", f"Submit clicked, outcome unclear: {reason}")
        repo.notify(conn, "needs_manual", f"Check if it went through: {job['title']} at {job['company_name']}",
                    "Submit was clicked but no confirmation appeared. Check your email or the employer "
                    "site before trying again. " + reason, job_id)
    else:
        repo.set_job_status(conn, job_id, "needs_manual", f"Autofill stopped before submitting: {reason}")
        repo.notify(conn, "needs_manual", f"Finish manually: {job['title']} at {job['company_name']}",
                    "Nothing was sent. " + reason, job_id)
    return report.to_json()


def mark_submitted_manually(conn, job_id: int) -> None:
    packet = repo.get_packet(conn, job_id)
    if packet is None:
        conn.execute("INSERT INTO packets (job_id) VALUES (%s)", (job_id,))
    conn.execute(
        "UPDATE packets SET submitted_at = coalesce(submitted_at, clock_timestamp()),"
        " submitted_fields = coalesce(submitted_fields, fields) WHERE job_id = %s", (job_id,))
    repo.set_job_status(conn, job_id, "submitted", "You marked this as submitted")
