"""Resume input (PDF or Typst) and PDF rendering through Typst."""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
from datetime import date
from importlib import resources

import typst
from pypdf import PdfReader

from . import prompts, repo
from .llm import complete_json, get_llm

PAPER = os.environ.get("RESUME_PAPER", "us-letter")
MAX_UPLOAD = 5_000_000


class TypstError(RuntimeError):
    pass


def pdf_text(content: bytes) -> str:
    reader = PdfReader(io.BytesIO(content))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    return re.sub(r"[ \t]+", " ", text).strip()


def compile_typst(source: str, sys_inputs: dict[str, str] | None = None) -> bytes:
    """Compile a standalone Typst document to PDF bytes."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "main.typ")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        try:
            return typst.compile(path, root=tmp, sys_inputs=sys_inputs or {})
        except Exception as e:  # typst raises its own error types
            raise TypstError(str(e)) from e


def typst_to_text(source: str) -> str:
    """Best-effort plain text from Typst: compile and read the PDF, else strip markup."""
    try:
        return pdf_text(compile_typst(source))
    except TypstError:
        text = re.sub(r"(?m)^\s*//.*$", "", source)
        text = re.sub(r"#(set|show|import|let)[^\n]*", "", text)
        text = re.sub(r"[#*_=\[\]{}]", " ", text)
        return re.sub(r"[ \t]+", " ", text).strip()


def read_upload(filename: str, content: bytes) -> tuple[str, str]:
    """Return (kind, text) for an uploaded resume, or raise ValueError."""
    if len(content) > MAX_UPLOAD:
        raise ValueError("resume file is larger than 5 MB")
    name = filename.lower()
    if name.endswith(".pdf") or content[:5] == b"%PDF-":
        text = pdf_text(content)
        if len(text) < 50:
            raise ValueError("couldn't read text from this PDF (is it a scanned image?)")
        return "pdf", text
    if name.endswith(".typ"):
        source = content.decode("utf-8")
        return "typst", typst_to_text(source)
    raise ValueError("upload a .pdf or .typ file")


def _template(name: str) -> str:
    return (resources.files("jobpilot") / "typst_templates" / name).read_text()


def render_resume_pdf(data: dict) -> bytes:
    return compile_typst(_template("resume.typ"),
                         {"data": json.dumps(data), "paper": PAPER})


def render_cover_letter_pdf(body: str, profile: dict, company: str) -> bytes:
    contact = [x for x in (profile.get("email"), profile.get("phone"), profile.get("location"),
                           profile.get("linkedin")) if x]
    data = {
        "name": profile.get("full_name") or "",
        "contact": contact,
        "date": date.today().strftime("%B %-d, %Y"),
        "greeting": f"Dear {company} hiring team," if company else "Dear Hiring Team,",
        "paragraphs": [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()],
    }
    return compile_typst(_template("cover_letter.typ"), {"data": json.dumps(data), "paper": PAPER})


def digest_resume(conn, resume_id: int) -> dict:
    """Cheap-model summary of the resume plus the search terms discovery uses."""
    resume = repo.get_resume(conn, resume_id)
    if not resume:
        return {"skipped": "resume gone"}
    profile = repo.get_profile(conn)
    data = complete_json(get_llm("cheap"), prompts.DIGEST_SYSTEM,
                         prompts.digest_prompt(resume["text"], profile),
                         schema=prompts.DIGEST_SCHEMA, max_tokens=1500)
    if not isinstance(data, dict):
        raise RuntimeError("resume digest was not a JSON object")
    terms = [t.strip() for t in data.get("search_terms") or [] if isinstance(t, str) and t.strip()]
    repo.set_resume_digest(conn, resume_id, data, terms[:12])
    return {"search_terms": terms[:12]}
