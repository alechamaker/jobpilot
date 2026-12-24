"""Company research: find the company's website, read a few pages, summarise.

The website is found, in order of preference, from: a URL you set on the
dashboard, the HN post's company link, links inside the posting, the apply
URL's domain, and finally a guess by the cheap model that must be verified by
fetching it. If none works, the brief is written from the posting alone and
says so.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from . import net, prompts, repo
from .config import get_settings
from .llm import complete_json, get_llm
from .models import normalize_name

log = logging.getLogger(__name__)

NOT_COMPANY_SITES = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "linkedin.com", "twitter.com", "x.com",
    "facebook.com", "instagram.com", "glassdoor.com", "youtube.com", "github.com",
    "medium.com", "remotive.com", "arbeitnow.com", "ycombinator.com", "google.com",
    "forms.gle", "notion.site", "workable.com", "bamboohr.com", "smartrecruiters.com",
    "myworkdayjobs.com", "indeed.com", "wellfound.com", "angel.co", "tiktok.com",
    "calendly.com", "typeform.com", "docs.google.com", "bit.ly", "jobs.ashbyhq.com",
    "recruitee.com", "teamtailor.com", "personio.de", "join.com", "breezy.hr",
)
PAGE_HINTS = re.compile(r"about|company|mission|product|platform|customers|story|what-we-do|solutions",
                        re.I)


def _host(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _is_excluded(url: str) -> bool:
    h = _host(url)
    return not h or any(h == d or h.endswith("." + d) for d in NOT_COMPANY_SITES)


def _name_tokens(company: str) -> list[str]:
    return [t for t in normalize_name(company).split() if len(t) >= 3]


def _resembles(url: str, company: str) -> bool:
    host = _host(url).replace("-", "")
    toks = _name_tokens(company)
    joined = "".join(toks)
    return bool(toks) and (joined in host or any(t in host for t in toks))


def _root(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme or 'https'}://{p.netloc}"


def candidate_websites(job: dict, company: dict) -> list[tuple[str, str]]:
    """(url, source) candidates, best first, without any network access."""
    cands: list[tuple[str, str]] = []
    if company.get("website"):
        cands.append((company["website"], company.get("website_source") or "user"))
    raw = job.get("raw") or {}
    if raw.get("company_url"):
        cands.append((raw["company_url"], "posting"))
    links = net.extract_links(raw.get("description_html") or "", job.get("url") or "")
    for url, _text in links:
        if not _is_excluded(url) and _resembles(url, company["name"]):
            cands.append((_root(url), "posting"))
    for url in (job.get("apply_url"), job.get("url")):
        if url and not _is_excluded(url) and _resembles(url, company["name"]):
            cands.append((_root(url), "posting"))
    seen, out = set(), []
    for url, src in cands:
        if not url.startswith("http"):
            url = "https://" + url.lstrip("/")
        key = _host(url)
        if key and key not in seen:
            seen.add(key)
            out.append((url, src))
    return out


def _verify(url: str, company: str, strict: bool) -> tuple[str, str] | None:
    """Fetch the page; return (final_url, html) if it plausibly belongs to the company."""
    try:
        r = net.safe_get(url)
    except Exception as e:
        log.info("website candidate %s failed: %s", url, e)
        return None
    if r.status_code >= 400 or "html" not in r.headers.get("content-type", "html"):
        return None
    if strict:
        head = net.html_to_text(r.text, max_chars=4000).lower()
        if not any(t in head for t in _name_tokens(company)):
            return None
    return str(r.url), r.text


def crawl(home_url: str, home_html: str, max_pages: int = 3) -> list[tuple[str, str]]:
    pages = [(home_url, net.html_to_text(home_html, max_chars=6000))]
    host = _host(home_url)
    picked: list[str] = []
    for url, text in net.extract_links(home_html, home_url):
        if _host(url) != host or url.rstrip("/") == home_url.rstrip("/"):
            continue
        path = urlparse(url).path
        if PAGE_HINTS.search(path) or PAGE_HINTS.search(text or ""):
            clean = url.split("#")[0]
            if clean not in picked:
                picked.append(clean)
    for url in picked[:max_pages]:
        try:
            r = net.safe_get(url)
            if r.status_code < 400:
                pages.append((url, net.html_to_text(r.text, max_chars=6000)))
        except Exception as e:
            log.info("skip %s: %s", url, e)
    return pages


def research_company(conn, company_id: int, job_id: int | None = None) -> dict:
    company = repo.get_company(conn, company_id)
    if not company:
        return {"skipped": "company gone"}
    job = repo.get_job(conn, job_id) if job_id else conn.execute(
        "SELECT * FROM jobs WHERE company_id = %s ORDER BY id DESC LIMIT 1", (company_id,)
    ).fetchone()
    job = job or {}
    role = "smart" if get_settings().research_role == "smart" else "cheap"
    llm = get_llm(role)

    found: tuple[str, str] | None = None
    source = None
    for url, src in candidate_websites(job, company):
        found = _verify(url, company["name"], strict=False)
        if found:
            source = src
            break
    if not found:
        try:
            guess = complete_json(get_llm("cheap"), prompts.DOMAIN_SYSTEM,
                                  prompts.domain_prompt(company["name"], job.get("description") or ""),
                                  max_tokens=100)
            url = (guess or {}).get("website") or ""
            if url and not _is_excluded(url):
                found = _verify(url if url.startswith("http") else "https://" + url,
                                company["name"], strict=True)
                source = "guess" if found else None
        except Exception as e:
            log.info("domain guess failed: %s", e)

    if found:
        home_url, home_html = found
        pages = crawl(home_url, home_html)
        website = _root(home_url)
    else:
        pages = [(job.get("url") or "job posting", (job.get("description") or "")[:6000])]
        website = None

    summary = complete_json(llm, prompts.COMPANY_SYSTEM,
                            prompts.company_prompt(company["name"], pages),
                            schema=prompts.COMPANY_SCHEMA, max_tokens=1200)
    if not isinstance(summary, dict):
        raise RuntimeError("company summary was not a JSON object")
    summary["sources"] = [u for u, _ in pages]
    summary["based_on"] = "website" if found else "job posting only (website not found)"
    summary["model"] = llm.name
    repo.update_company(conn, company_id, summary=summary, research_status="done",
                        research_error=None, researched_at=datetime.now(timezone.utc),
                        website=website or company.get("website"),
                        website_source=source or company.get("website_source"))
    return {"website": website, "pages": len(pages)}
