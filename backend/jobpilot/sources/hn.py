"""Hacker News "Ask HN: Who is hiring?" via the free Algolia search API.

The cheap model's search terms are used as queries inside the newest monthly
thread; each matching top-level comment is turned into structured postings by
the cheap model (comments are free text, often listing several roles).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .. import net, prompts
from ..llm import LLM, LLMError, complete_json
from ..models import JobPosting
from .ats import apply_url_for, find_ats_refs

log = logging.getLogger(__name__)

ALGOLIA = "https://hn.algolia.com/api/v1"


def latest_thread() -> dict | None:
    data = net.get_json(f"{ALGOLIA}/search_by_date",
                        params={"tags": "story,author_whoishiring", "hitsPerPage": 20})
    for hit in data.get("hits", []):
        if (hit.get("title") or "").lower().startswith("ask hn: who is hiring"):
            return {"id": hit["objectID"], "title": hit["title"],
                    "created_at": hit.get("created_at")}
    return None


def search_comments(story_id: str, terms: list[str], per_term: int = 40) -> list[dict]:
    seen: dict[str, dict] = {}
    for term in terms:
        data = net.get_json(f"{ALGOLIA}/search", params={
            "tags": f"comment,story_{story_id}", "query": term, "hitsPerPage": per_term})
        for hit in data.get("hits", []):
            if str(hit.get("parent_id")) != str(story_id):
                continue  # replies, not postings
            seen.setdefault(hit["objectID"], hit)
    return list(seen.values())


_URL_RE = re.compile(r"https?://[^\s<>\"')]+|(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/[^\s<>\"')]*", re.I)
_APPLY_HINT = re.compile(r"apply|career|jobs?\b|position|opening|greenhouse|lever\.co|ashbyhq|workable", re.I)


def _norm_url(url: str) -> str:
    u = re.sub(r"^https?://", "", url.strip().lower())
    u = re.sub(r"^www\.", "", u)
    return u.rstrip("/.,;:)")


def comment_links(html: str, text: str) -> list[str]:
    """Every link in a comment: hrefs plus bare URLs typed in the text."""
    found = [u for u, _ in net.extract_links(html, "https://news.ycombinator.com/")
             if "news.ycombinator.com" not in u]
    found += [m.group(0) for m in _URL_RE.finditer(text)]
    out, seen = [], set()
    for u in found:
        full = u if u.lower().startswith("http") else "https://" + u
        key = _norm_url(full)
        if key and key not in seen:
            seen.add(key)
            out.append(full.rstrip(".,;:"))
    return out


def verified_url(candidate: str | None, links: list[str]) -> str | None:
    """Keep a model-proposed link only if it really is in the comment (models invent URLs)."""
    if not candidate:
        return None
    key = _norm_url(candidate)
    for link in links:
        if _norm_url(link) == key:
            return link
    return None


def comment_to_postings(hit: dict, llm: LLM) -> list[JobPosting]:
    html = hit.get("comment_text") or ""
    text = net.html_to_text(html, max_chars=8000)
    data = complete_json(llm, prompts.HN_SYSTEM, prompts.hn_prompt(text),
                         schema=prompts.HN_SCHEMA, max_tokens=800)
    if not isinstance(data, dict) or not data.get("is_job_post"):
        return []
    company = (data.get("company") or "").strip() or text.split("|")[0].strip()[:80]
    comment_url = f"https://news.ycombinator.com/item?id={hit['objectID']}"
    created = hit.get("created_at")
    posted = datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None
    refs = [r for r in find_ats_refs(html) if r.job_id]
    links = comment_links(html, text)
    apply_like = [u for u in links if _APPLY_HINT.search(u)]
    out = []
    for i, role in enumerate((data.get("roles") or [])[:5]):
        title = (role.get("title") or "").strip()
        if not title:
            continue
        proposed = (role.get("apply_url") or "").strip() or None
        apply_url = verified_url(proposed, links)
        if apply_url is None and len(apply_like) == 1:
            apply_url = apply_like[0]  # the comment's only application-looking link
        p = JobPosting(
            source="hn",
            external_id=f"{hit['objectID']}#{i}",
            url=comment_url,
            apply_url=apply_url,
            title=title,
            company_name=company or "Unknown",
            location=(role.get("location") or "").strip() or None,
            remote=bool(role.get("remote")) or None,
            description=text,
            posted_at=posted or datetime.now(timezone.utc),
            raw={"hn_id": hit["objectID"], "author": hit.get("author"),
                 "company_url": verified_url(data.get("company_url"), links) or "",
                 "model_apply_url": proposed or "", "description_html": html},
        )
        if len(refs) == 1:
            ref = refs[0]
            p.ats, p.ats_token, p.ats_job_id = ref.ats, ref.token, ref.job_id
            p.apply_url = apply_url_for(ref.ats, ref.token, ref.job_id)  # the real form page
        out.append(p)
    return out


def fetch_hn(terms: list[str], llm: LLM, max_comments: int = 40,
             skip_ids: set[str] | None = None) -> list[JobPosting]:
    """Postings from the newest thread matching ``terms``, skipping comments already stored."""
    thread = latest_thread()
    if not thread:
        return []
    skip = skip_ids or set()
    hits = [h for h in search_comments(thread["id"], terms[:8]) if h["objectID"] not in skip]
    hits.sort(key=lambda h: h.get("created_at") or "", reverse=True)
    postings: list[JobPosting] = []
    for hit in hits[:max_comments]:
        try:
            postings.extend(comment_to_postings(hit, llm))
        except LLMError as e:
            log.warning("HN extraction failed for %s: %s", hit.get("objectID"), e)
    return postings
