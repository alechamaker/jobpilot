"""Add a single job by URL (any Greenhouse/Lever/Ashby link, or any posting page)."""
from __future__ import annotations

import hashlib

from . import net, prompts, repo, tasks
from .llm import complete_json, get_llm
from .models import JobPosting
from .sources import ats as ats_src


def import_url(conn, url: str) -> dict:
    url = url.strip()
    net.assert_public_url(url)
    posting: JobPosting | None = None
    ref = ats_src.parse_ats_url(url)
    if ref and ref.job_id:
        posting = ats_src.fetch_single(ref)
        if posting is None:
            raise RuntimeError(f"couldn't find job {ref.job_id} on the {ref.ats} board '{ref.token}'")
        board = conn.execute("SELECT company_name FROM boards WHERE ats = %s AND token = %s",
                             (ref.ats, ref.token)).fetchone()
        if board and board["company_name"]:
            posting.company_name = board["company_name"]
        elif ref.ats in ("lever", "ashby"):
            posting.company_name = ref.token.replace("-", " ").title()
    else:
        r = net.safe_get(url)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code} fetching {url}")
        text = net.html_to_text(r.text, max_chars=20000)
        data = complete_json(get_llm("cheap"), prompts.PAGE_SYSTEM, prompts.page_prompt(url, text),
                             schema=prompts.PAGE_SCHEMA, max_tokens=300)
        posting = JobPosting(
            source="manual",
            external_id=hashlib.sha256(url.encode()).hexdigest()[:24],
            url=url, apply_url=url,
            title=(data.get("title") or "Untitled role").strip(),
            company_name=(data.get("company") or "Unknown").strip(),
            location=(data.get("location") or "").strip() or None,
            remote=bool(data.get("remote")) or None,
            description=text,
            raw={"description_html": r.text[:50000]},
        )
        refs = [x for x in ats_src.find_ats_refs(r.text) if x.job_id]
        if len(refs) == 1:
            posting.ats, posting.ats_token, posting.ats_job_id = refs[0].ats, refs[0].token, refs[0].job_id
            posting.apply_url = ats_src.apply_url_for(refs[0].ats, refs[0].token, refs[0].job_id)
    job_id, created = repo.insert_job(conn, posting, status="matched")
    if created:
        repo.add_event(conn, job_id, "imported", f"Added by you from {url}")
    tasks.enqueue(conn, "score_job", {"job_id": job_id, "keep_status": True},
                  dedupe_key=f"score:{job_id}")
    return {"job_id": job_id, "created": created}
