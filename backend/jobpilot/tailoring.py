"""Prepare an application: tailored resume, cover letter (when applicable), form fields.

Everything produced here lands on the packet in status ``ready``; nothing is
sent until you review it on the dashboard and confirm.
"""
from __future__ import annotations

import logging
import re

from . import fields as F
from . import prompts, repo, tasks
from .llm import LLMError, complete_json, get_llm
from .models import CONFIRMABLE, PREPARABLE, normalize_name
from .resume import TypstError, compile_typst, pdf_text, render_cover_letter_pdf, render_resume_pdf
from .sources.ats import fetch_greenhouse_questions

log = logging.getLogger(__name__)

_NUM_RE = re.compile(r"[$€£]?\d[\d,.]*\s?(?:%|k|m|bn|x|\+)?", re.I)


def new_figures(original: str, tailored: str) -> list[str]:
    """Numbers/metrics in the tailored text that aren't in the original resume."""
    def norm(s: str) -> str:
        return s.lower().replace(",", "").replace(" ", "").rstrip(".")
    orig = {norm(m) for m in _NUM_RE.findall(original)}
    out = []
    for m in _NUM_RE.findall(tailored):
        n = norm(m)
        if len(n) >= 2 and n not in orig and n not in out and not re.fullmatch(r"(19|20)\d\d", n):
            out.append(m.strip())
    return out[:10]


def unknown_employers(original: str, data: dict) -> list[str]:
    orig = normalize_name(original)
    out = []
    for exp in data.get("experience") or []:
        company = normalize_name(exp.get("company") or "")
        if company and company not in orig:
            out.append(exp.get("company"))
    return out


def decide_cover_letter(policy: str, job: dict, form_fields: list[dict] | None) -> tuple[bool, str]:
    for f in form_fields or []:
        if f.get("key") == "cover_letter" and f.get("required"):
            return True, ("the application form requires one" +
                          (" (overrides your 'never' setting)" if policy == "never" else ""))
    if policy == "always":
        return True, "your settings: always write one"
    if policy == "never":
        return False, "your settings: never write one"
    if re.search(r"cover letter|motivation(al)? letter|letter of motivation",
                 job.get("description") or "", re.I):
        return True, "the posting asks for one"
    return False, "not requested by the posting or form"


def _parse_typst_reply(text: str) -> tuple[str, list[str]]:
    m = re.search(r"```(?:typst|typ)?\s*\n(.*?)```", text, re.S)
    if not m:
        raise LLMError("no ```typst block in reply")
    changes = []
    tail = text[m.end():]
    if "CHANGES:" in tail:
        for line in tail.split("CHANGES:", 1)[1].splitlines():
            line = line.strip().lstrip("-*• ").strip()
            if line:
                changes.append(line)
    return m.group(1).strip() + "\n", changes[:12]


def tailor_resume(resume: dict, job: dict, profile: dict) -> dict:
    """Returns {pdf, typst, changes, warnings, method}."""
    llm = get_llm("smart")
    warnings: list[str] = []
    if resume["kind"] == "typst":
        source = bytes(resume["content"]).decode("utf-8")
        error = None
        for _attempt in range(2):
            reply = llm.complete(prompts.TAILOR_SYSTEM,
                                 prompts.tailor_typst_prompt(source, job, error), max_tokens=8000)
            try:
                tailored, changes = _parse_typst_reply(reply)
                pdf = compile_typst(tailored)
            except (LLMError, TypstError) as e:
                error = str(e)[:1000]
                continue
            text = pdf_text(pdf)
            figs = new_figures(resume["text"], text)
            if figs:
                warnings.append("Numbers not in your original resume: " + ", ".join(figs))
            return {"pdf": pdf, "typst": tailored, "changes": changes, "warnings": warnings,
                    "method": "edited your Typst source"}
        warnings.append(f"Couldn't edit your Typst source ({error}); used the built-in template.")

    data = complete_json(llm, prompts.TAILOR_SYSTEM, prompts.tailor_json_prompt(resume["text"], job),
                         schema=prompts.RESUME_SCHEMA, max_tokens=6000)
    if not isinstance(data, dict) or not data.get("experience"):
        raise LLMError("tailored resume JSON was missing experience")
    if not data.get("name"):
        data["name"] = profile.get("full_name") or ""
    if not data.get("contact"):
        data["contact"] = [x for x in (profile.get("email"), profile.get("phone"),
                                       profile.get("location"), profile.get("linkedin"),
                                       profile.get("github")) if x]
    bad = unknown_employers(resume["text"], data)
    if bad:
        warnings.append("Employers not found in your original resume: " + ", ".join(bad))
    flat = " ".join(" ".join(e.get("bullets") or []) for e in data["experience"]) + " " + (data.get("summary") or "")
    figs = new_figures(resume["text"], flat)
    if figs:
        warnings.append("Numbers not in your original resume: " + ", ".join(figs))
    changes = [str(c) for c in data.pop("changes", []) or []][:12]
    pdf = render_resume_pdf(data)
    return {"pdf": pdf, "typst": None, "data": data, "changes": changes, "warnings": warnings,
            "method": "rewrote into the built-in template"}


def write_cover_letter(resume: dict, job: dict, profile: dict, company_brief: str) -> tuple[str, bytes]:
    llm = get_llm("smart")
    body = llm.complete(prompts.COVER_SYSTEM,
                        prompts.cover_letter_prompt(resume["text"], job, company_brief, profile),
                        max_tokens=1200).strip()
    body = re.sub(r"^(dear[^\n]*\n)", "", body, flags=re.I).strip()
    body = re.sub(r"\n(sincerely|best regards|regards|best),?\s*\n.*$", "", body, flags=re.I | re.S).strip()
    return body, render_cover_letter_pdf(body, profile, job.get("company_name") or "")


def build_fields(job: dict, profile: dict, needs_cover: bool) -> tuple[list[dict], dict]:
    """Form fields for this job, plus info about where they came from."""
    info: dict = {}
    if job.get("ats") == "greenhouse" and job.get("ats_token") and job.get("ats_job_id"):
        try:
            data = fetch_greenhouse_questions(job["ats_token"], job["ats_job_id"])
            info["form_source"] = "greenhouse job API (exact form)"
            return F.greenhouse_fields(data, profile, needs_cover), info
        except Exception as e:
            info["form_error"] = str(e)[:300]
    info["form_source"] = {
        "lever": "Lever standard form (custom questions are detected during autofill preview)",
        "ashby": "Ashby standard form (custom questions are detected during autofill preview)",
    }.get(job.get("ats") or "", "standard fields (non-ATS form; autofill matches by label)")
    return F.standard_fields(profile, needs_cover), info


def prepare_application(conn, job_id: int) -> dict:
    """Research + tailoring + fields. Slow model calls run with no row locks held;
    the result is written only if the job is still 'preparing' at the end."""
    status = repo.lock_job_status(conn, job_id)
    if status is None:
        return {"skipped": "job gone"}
    if status not in PREPARABLE:
        return {"skipped": f"job is {status}"}
    existing = repo.get_packet(conn, job_id)
    if existing and existing.get("submitted_at"):
        return {"skipped": "already submitted"}
    resume_row = repo.get_active_resume(conn)
    if not resume_row:
        raise RuntimeError("upload a resume in Settings first")
    job = repo.get_job(conn, job_id)
    profile = repo.get_profile(conn)
    repo.set_job_status(conn, job_id, "preparing", "Preparing application")
    if job.get("company_research_status") in (None, "none", "failed") and job.get("company_id"):
        tasks.enqueue(conn, "research_company",
                      {"company_id": job["company_id"], "job_id": job_id},
                      dedupe_key=f"research:{job['company_id']}")
    conn.commit()  # release the lock; make 'preparing' and the research task visible

    # Cover-letter decision needs to know whether the form requires one.
    form_fields, form_info = build_fields(job, profile, needs_cover=True)
    needs_cover, cover_reason = decide_cover_letter(profile.get("cover_letter_policy", "auto"),
                                                    job, form_fields)
    if not needs_cover:
        form_fields = [f for f in form_fields if f["key"] != "cover_letter" or f["required"]]

    tailored = tailor_resume(resume_row, job, profile)

    cover_text, cover_pdf = None, None
    if needs_cover:
        brief = ((job.get("company_summary") or {}).get("what_they_do")) or ""
        cover_text, cover_pdf = write_cover_letter(resume_row, job, profile, brief)

    questions = F.model_questions(form_fields)
    if questions:
        try:
            reply = complete_json(get_llm("smart"), prompts.QUESTIONS_SYSTEM,
                                  prompts.questions_prompt(questions, profile, resume_row["text"], job),
                                  schema=prompts.ANSWERS_SCHEMA, max_tokens=3000)
            F.apply_answers(form_fields, (reply or {}).get("answers") or [])
        except LLMError as e:
            for q in questions:
                q["needs_review"], q["note"] = True, f"model failed: {e}"[:300]
    F.mark_review_flags(form_fields)
    conn.commit()  # end the read-only transaction opened by the calls above

    # Write only if nobody changed the job meanwhile (dismissed, submitted, ...).
    status = repo.lock_job_status(conn, job_id)
    if status != "preparing":
        return {"discarded": f"job became {status} while preparing"}
    repo.upsert_packet(
        conn, job_id,
        fields=form_fields,
        resume_typst=tailored.get("typst"),
        resume_pdf=tailored["pdf"],
        resume_warnings=tailored["warnings"],
        needs_cover_letter=needs_cover,
        cover_letter_reason=cover_reason,
        cover_letter=cover_text,
        cover_letter_pdf=cover_pdf,
        model_info={"smart": get_llm("smart").name, "resume_method": tailored["method"],
                    "resume_changes": tailored["changes"],
                    "resume_plain_text": pdf_text(tailored["pdf"])[:20000], **form_info},
        preview_screenshot=None, preview_report=None, preview_at=None, preview_version=None,
        confirmed_at=None, confirmed_version=None,
    )
    repo.set_job_status(conn, job_id, "ready", "Application packet ready for review")
    review = [f["label"] for f in form_fields if f.get("needs_review")]
    repo.notify(conn, "ready", f"Ready for review: {job['title']} at {job['company_name']}",
                f"{len(review)} field(s) need your attention" if review else "All fields filled",
                job_id)
    return {"fields": len(form_fields), "needs_review": len(review), "cover_letter": needs_cover}


def regenerate_cover_letter(conn, job_id: int) -> dict:
    job = repo.get_job(conn, job_id)
    resume_row = repo.get_active_resume(conn)
    profile = repo.get_profile(conn)
    if not job or not resume_row or job["status"] not in CONFIRMABLE:
        return {"skipped": True}
    conn.commit()
    brief = ((job.get("company_summary") or {}).get("what_they_do")) or ""
    text, pdf = write_cover_letter(resume_row, job, profile, brief)
    conn.commit()
    status = repo.lock_job_status(conn, job_id)
    if status not in CONFIRMABLE:
        return {"discarded": f"job became {status}"}
    packet = repo.get_packet(conn, job_id, for_update=True) or {}
    form_fields = packet.get("fields") or []
    if not any(f["key"] == "cover_letter" for f in form_fields):
        form_fields.append(F.field("cover_letter", "Cover letter", "file", value="cover_letter",
                                   source="file", selector={"name": "cover_letter", "id": "cover_letter"}))
    repo.upsert_packet(conn, job_id, cover_letter=text, cover_letter_pdf=pdf,
                       needs_cover_letter=True, cover_letter_reason="you asked for one",
                       fields=form_fields)
    repo.add_event(conn, job_id, "cover_letter", "Cover letter generated; preview again before submitting")
    return {"ok": True}
