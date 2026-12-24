"""Resume handling, form fields, tailoring and company research."""
import pytest

from jobpilot import fields as F
from jobpilot import net, repo, research, resume, tailoring
from jobpilot.models import JobPosting

from .conftest import DIGEST, PROFILE, RESUME_TEXT

GH_FORM = {
    "id": 4011, "title": "Senior Backend Engineer",
    "questions": [
        {"required": True, "label": "First Name", "fields": [{"name": "first_name", "type": "input_text"}]},
        {"required": True, "label": "Last Name", "fields": [{"name": "last_name", "type": "input_text"}]},
        {"required": True, "label": "Email", "fields": [{"name": "email", "type": "input_text"}]},
        {"required": True, "label": "Resume/CV", "fields": [
            {"name": "resume", "type": "input_file"}, {"name": "resume_text", "type": "textarea"}]},
        {"required": False, "label": "Cover Letter", "fields": [
            {"name": "cover_letter", "type": "input_file"}]},
        {"required": False, "label": "LinkedIn Profile", "fields": [{"name": "question_1", "type": "input_text"}]},
        {"required": True, "label": "Will you now or in the future require visa sponsorship?",
         "fields": [{"name": "question_2", "type": "multi_value_single_select",
                     "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}]}]},
        {"required": True, "label": "Why do you want to work at Acme?",
         "fields": [{"name": "question_3", "type": "textarea"}]},
        {"required": True, "label": "How many years of Go experience?",
         "fields": [{"name": "question_4", "type": "multi_value_single_select",
                     "values": [{"label": "0-2", "value": 10}, {"label": "3-5", "value": 11},
                                {"label": "6+", "value": 12}]}]},
    ],
    "compliance": [{"type": "eeoc", "questions": [
        {"required": False, "label": "Gender", "fields": [{"name": "gender", "type": "multi_value_single_select",
         "values": [{"label": "Male", "value": 1}, {"label": "Female", "value": 2},
                    {"label": "Decline To Self Identify", "value": 3}]}]}]}],
}


# --- resume ---------------------------------------------------------------------

def test_render_resume_and_read_back_handles_markup_characters():
    data = {"name": "Jane #Doe", "headline": "Engineer $5 *bold* _x_ @ref <tag> [b]",
            "contact": ["jane@example.com"], "summary": "Likes `code` and \\backslashes",
            "experience": [{"title": "SWE", "company": "Paylane", "dates": "2021–2025",
                            "bullets": ["Cut latency by 35%", "= not a heading"]}],
            "skills": [{"group": "Languages", "items": ["Python", "Go"]}],
            "education": [{"degree": "B.S.", "school": "State U"}]}
    pdf = resume.render_resume_pdf(data)
    text = resume.pdf_text(pdf)
    for s in ("Jane #Doe", "$5 *bold*", "Paylane", "35%", "= not a heading"):
        assert s in text


def test_read_upload_pdf_and_typst():
    pdf = resume.render_resume_pdf({"name": "Jane Doe", "summary": "x" * 80, "experience": [],
                                    "skills": []})
    kind, text = resume.read_upload("me.pdf", pdf)
    assert kind == "pdf" and "Jane Doe" in text
    kind, text = resume.read_upload("me.typ", b"= Jane Doe\nBackend engineer.")
    assert kind == "typst" and "Backend engineer" in text
    with pytest.raises(ValueError):
        resume.read_upload("me.docx", b"x")


def test_cover_letter_pdf():
    pdf = resume.render_cover_letter_pdf("First para.\n\nSecond para.", PROFILE, "Acme")
    text = resume.pdf_text(pdf)
    assert "Dear Acme hiring team" in text and "Second para." in text and "Jane Doe" in text


def test_digest_resume(conn, cheap):
    rid = repo.add_resume(conn, "r.pdf", "pdf", b"x", RESUME_TEXT)
    cheap.on(r"Summarise this resume", DIGEST)
    assert resume.digest_resume(conn, rid)["search_terms"] == DIGEST["search_terms"]
    assert repo.get_active_resume(conn)["digest"]["seniority"] == "senior"


# --- fields ---------------------------------------------------------------------

def test_greenhouse_fields_mapping():
    fs = F.greenhouse_fields(GH_FORM, {**PROFILE, "needs_sponsorship": False}, needs_cover_letter=False)
    by = {f["key"]: f for f in fs}
    assert by["first_name"]["value"] == "Jane" and by["last_name"]["value"] == "Doe"
    assert by["resume"]["type"] == "file" and "cover_letter" not in by  # optional + not needed
    assert by["question_1"]["value"] == PROFILE["linkedin"]
    assert by["question_2"]["value"] == "No" and by["question_2"]["source"] == "profile"
    assert by["question_3"]["source"] == "model" and by["question_4"]["options"] == ["0-2", "3-5", "6+"]
    assert by["gender"]["value"] == "Decline To Self Identify" and by["gender"]["needs_review"]
    assert by["question_2"]["option_values"]["No"] == 0


def test_apply_answers_validates_options():
    fs = F.greenhouse_fields(GH_FORM, PROFILE, needs_cover_letter=False)
    F.apply_answers(fs, [
        {"key": "question_3", "value": "Payments at scale.", "confidence": "high"},
        {"key": "question_4", "value": "about 7 years", "confidence": "high"},
    ])
    by = {f["key"]: f for f in fs}
    assert by["question_3"]["value"] == "Payments at scale." and not by["question_3"]["needs_review"]
    assert by["question_4"]["value"] == "" and by["question_4"]["needs_review"]
    assert F.missing_required(fs) == ["How many years of Go experience?"]


def test_standard_fields():
    fs = F.standard_fields(PROFILE, needs_cover_letter=True)
    keys = [f["key"] for f in fs]
    assert "cover_letter" in keys and "resume" in keys
    assert next(f for f in fs if f["key"] == "email")["value"] == "jane@example.com"


def test_decide_cover_letter():
    assert tailoring.decide_cover_letter("never", {"description": "cover letter"}, [])[0] is False
    assert tailoring.decide_cover_letter("always", {}, [])[0] is True
    assert tailoring.decide_cover_letter("auto", {"description": "Please include a cover letter"}, [])[0]
    assert not tailoring.decide_cover_letter("auto", {"description": "x"},
                                             [{"key": "cover_letter", "required": False}])[0]
    assert tailoring.decide_cover_letter("auto", {"description": "x"},
                                         [{"key": "cover_letter", "required": True}])[0]


def test_hallucination_guards():
    assert tailoring.new_figures("cut latency 35% for 2M users", "cut latency 35% and 50% for 2M") == ["50%"]
    assert tailoring.new_figures("joined in 2019", "since 2019 and 2021") == []
    data = {"experience": [{"company": "Paylane"}, {"company": "Google"}]}
    assert tailoring.unknown_employers(RESUME_TEXT, data) == ["Google"]


# --- prepare_application ---------------------------------------------------------

def _gh_job(conn, description="Build payments APIs in Go."):
    p = JobPosting(source="greenhouse", external_id="acme:4011", url="https://acme.com/careers",
                   apply_url="https://job-boards.greenhouse.io/acme/jobs/4011",
                   title="Senior Backend Engineer", company_name="Acme", description=description,
                   ats="greenhouse", ats_token="acme", ats_job_id="4011")
    jid, _ = repo.insert_job(conn, p)
    repo.set_job_status(conn, jid, "matched")
    return jid


TAILORED = {
    "name": "Jane Doe", "headline": "Backend engineer for payments", "contact": ["jane@example.com"],
    "summary": "Payments backend engineer.",
    "experience": [{"title": "Senior Software Engineer", "company": "Paylane", "dates": "2021-2025",
                    "bullets": ["Built a Go ledger handling 40M transactions/day", "Cut p99 latency by 35%"]}],
    "skills": [{"group": "Languages", "items": ["Go", "Python"]}],
    "education": [{"degree": "B.S. Computer Science", "school": "State University"}],
    "changes": ["Led with the Go ledger work"],
}


def test_prepare_application_greenhouse(conn, http, cheap, smart, setup_candidate):
    jid = _gh_job(conn, "Build payments APIs in Go. Please attach a cover letter.")
    http.add(r"boards/acme/jobs/4011\?questions=true", json_body=GH_FORM)
    smart.on(r"Rewrite the resume", TAILORED)
    smart.on(r"Write the body of a cover letter", "I want to build Acme's payments.\n\nAt Paylane I built a ledger.")
    smart.on(r"Questions:", {"answers": [
        {"key": "question_3", "value": "I love payments.", "confidence": "high"},
        {"key": "question_4", "value": "3-5", "confidence": "low", "note": "resume says 6 yrs total"}]})

    out = tailoring.prepare_application(conn, jid)
    assert out["cover_letter"] is True
    job, packet = repo.get_job(conn, jid), repo.get_packet(conn, jid)
    assert job["status"] == "ready"
    assert bytes(packet["resume_pdf"]).startswith(b"%PDF")
    assert bytes(packet["cover_letter_pdf"]).startswith(b"%PDF")
    assert packet["resume_warnings"] == []
    by = {f["key"]: f for f in packet["fields"]}
    assert by["cover_letter"]["value"] == "cover_letter"
    assert by["question_4"]["value"] == "3-5" and by["question_4"]["needs_review"]
    assert packet["model_info"]["form_source"].startswith("greenhouse")
    assert any(n["kind"] == "ready" for n in repo.list_notifications(conn))
    # Company research was queued alongside.
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM tasks").fetchall()]
    assert "research_company" in kinds


def test_prepare_flags_invented_content(conn, http, smart, setup_candidate):
    jid = _gh_job(conn)
    http.add(r"questions=true", status=500, json_body={})
    bad = {**TAILORED, "experience": TAILORED["experience"] + [
        {"title": "Staff Engineer", "company": "Stripe", "dates": "2025", "bullets": ["Grew revenue 300%"]}]}
    smart.on(r"Rewrite the resume", bad)
    tailoring.prepare_application(conn, jid)
    packet = repo.get_packet(conn, jid)
    warnings = " ".join(packet["resume_warnings"])
    assert "Stripe" in warnings and "300%" in warnings
    assert "greenhouse" not in packet["model_info"]["form_source"]  # fell back to standard fields
    assert packet["needs_cover_letter"] is False


def test_prepare_typst_resume_edits_source(conn, http, smart, setup_candidate):
    source = "#set text(size: 10pt)\n= Jane Doe\n- Built a ledger at Paylane\n"
    rid = repo.add_resume(conn, "cv.typ", "typst", source.encode(), resume.typst_to_text(source))
    repo.set_resume_digest(conn, rid, DIGEST, [])
    jid = _gh_job(conn)
    http.add(r"questions=true", json_body={"questions": []})
    smart.on(r"written in Typst", "```typst\n#set text(size: 10pt)\n= Jane Doe\n- Built a Go ledger at Paylane\n```\nCHANGES:\n- mentioned Go")
    tailoring.prepare_application(conn, jid)
    packet = repo.get_packet(conn, jid)
    assert "Go ledger" in packet["resume_typst"]
    assert packet["model_info"]["resume_changes"] == ["mentioned Go"]


def test_prepare_typst_falls_back_when_it_wont_compile(conn, http, smart, setup_candidate):
    rid = repo.add_resume(conn, "cv.typ", "typst", b"= Jane\n", "Jane")
    repo.set_resume_digest(conn, rid, DIGEST, [])
    jid = _gh_job(conn)
    http.add(r"questions=true", json_body={"questions": []})
    smart.on(r"written in Typst", "```typst\n#let x = (\n```")
    smart.on(r"Rewrite the resume", TAILORED)
    tailoring.prepare_application(conn, jid)
    packet = repo.get_packet(conn, jid)
    assert packet["resume_typst"] is None
    assert any("built-in template" in w for w in packet["resume_warnings"])


# --- company research -------------------------------------------------------------

HOME = """<html><head><title>Acme - payments infrastructure</title></head><body>
<a href="/about">About us</a> <a href="/blog/post">Blog</a> <a href="https://twitter.com/acme">tw</a>
<h1>Acme moves money for platforms</h1></body></html>"""
ABOUT = "<html><body><p>Founded 2015. 300 employees. Customers include marketplaces.</p></body></html>"


def test_research_company_from_posting_link(conn, http, cheap, setup_candidate):
    p = JobPosting(source="remotive", external_id="1", url="https://remotive.com/1", title="Backend Engineer",
                   company_name="Acme", description="We build payments.",
                   raw={"description_html": 'Learn more at <a href="https://www.acme.com/">acme.com</a>'})
    jid, _ = repo.insert_job(conn, p)
    company_id = repo.get_job(conn, jid)["company_id"]
    http.add(r"^https://www\.acme\.com/?$", text=HOME)
    http.add(r"acme\.com/about", text=ABOUT)
    cheap.on(r"Using only the pages above", {"one_liner": "Payments infrastructure for platforms",
                                             "what_they_do": "Moves money.", "products": ["Ledger"]})
    out = research.research_company(conn, company_id, jid)
    assert out["pages"] == 2
    c = repo.get_company(conn, company_id)
    assert c["research_status"] == "done" and c["website"] == "https://www.acme.com"
    assert c["summary"]["based_on"] == "website" and c["summary"]["one_liner"].startswith("Payments")
    prompt = cheap.calls[-1][1]
    assert "300 employees" in prompt and "twitter" not in prompt


def test_research_falls_back_to_posting(conn, http, cheap, setup_candidate):
    p = JobPosting(source="arbeitnow", external_id="z", url="https://arbeitnow.com/z", title="Dev",
                   company_name="Obscure Co", description="We make widgets.")
    jid, _ = repo.insert_job(conn, p)
    cid = repo.get_job(conn, jid)["company_id"]
    cheap.on(r"official website", {"website": "https://obscure.example"})
    http.add(r"obscure\.example", text="<title>Parked domain</title>")  # doesn't mention the company
    cheap.on(r"Using only the pages above", {"one_liner": "Widgets", "what_they_do": "Widgets."})
    research.research_company(conn, cid, jid)
    c = repo.get_company(conn, cid)
    assert c["website"] is None and "posting only" in c["summary"]["based_on"]


def test_ssrf_guard_blocks_private_addresses():
    net.set_transport(None)
    for url in ("http://127.0.0.1:5432/", "http://localhost/", "http://10.0.0.1/", "file:///etc/passwd",
                "http://169.254.169.254/latest/meta-data/"):
        with pytest.raises(net.FetchError):
            net.assert_public_url(url)


def test_never_policy_still_writes_a_required_cover_letter():
    needs, reason = tailoring.decide_cover_letter("never", {}, [{"key": "cover_letter", "required": True}])
    assert needs and "overrides" in reason


def test_prepare_skips_submitted_jobs(conn, smart, setup_candidate):
    jid = _gh_job(conn)
    repo.upsert_packet(conn, jid, cover_letter="sent")
    conn.execute("UPDATE packets SET submitted_at = now() WHERE job_id = %s", (jid,))
    assert tailoring.prepare_application(conn, jid) == {"skipped": "already submitted"}
    repo.set_job_status(conn, jid, "submitted")
    assert "skipped" in tailoring.prepare_application(conn, jid)
    assert smart.calls == []


def test_prepare_discards_result_if_job_changed_meanwhile(conn, http, smart, setup_candidate):
    """E.g. the job was submitted or dismissed while the slow model calls ran."""
    from jobpilot import db
    jid = _gh_job(conn)
    http.add(r"questions=true", json_body={"questions": []})

    def tailor_while_user_dismisses(system, prompt):
        with db.connect() as other:
            repo.set_job_status(other, jid, "dismissed")
        return TAILORED
    smart.on(r"Rewrite the resume", tailor_while_user_dismisses)
    out = tailoring.prepare_application(conn, jid)
    assert "discarded" in out
    assert repo.get_job(conn, jid)["status"] == "dismissed" and repo.get_packet(conn, jid) is None
