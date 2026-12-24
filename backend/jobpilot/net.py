"""Outbound HTTP for the worker: polite defaults plus SSRF protection.

Job postings and company sites are untrusted input. Any URL that came from
them is fetched with :func:`safe_get`, which refuses non-http(s) schemes and
hosts that resolve to private, loopback or link-local addresses, so a posting
can't make the worker poke at Postgres, Ollama or your home router.
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .config import get_settings

MAX_BYTES = 3_000_000

_transport: httpx.BaseTransport | None = None
_skip_ssrf_check = False


class FetchError(RuntimeError):
    pass


def set_transport(transport: httpx.BaseTransport | None, *, skip_ssrf_check: bool = True) -> None:
    """Tests install an httpx.MockTransport here."""
    global _transport, _skip_ssrf_check
    _transport = transport
    _skip_ssrf_check = skip_ssrf_check if transport is not None else False


def client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        headers={"User-Agent": get_settings().http_user_agent,
                 "Accept-Language": "en-US,en;q=0.8"},
        transport=_transport,
        follow_redirects=False,
    )


def _resolve(host: str) -> list[str]:
    return [ai[4][0] for ai in socket.getaddrinfo(host, None)]


def is_public_url(url: str) -> bool:
    try:
        assert_public_url(url)
        return True
    except FetchError:
        return False


def assert_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FetchError(f"refusing non-http(s) URL: {url!r}")
    if _skip_ssrf_check:
        return
    try:
        addrs = _resolve(parsed.hostname)
    except socket.gaierror as e:
        raise FetchError(f"cannot resolve {parsed.hostname}: {e}") from e
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise FetchError(f"refusing to fetch non-public address {a} for {parsed.hostname}")


def get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
    """GET a JSON API (fixed, trusted hosts such as boards-api.greenhouse.io)."""
    with client(timeout) as c:
        r = c.get(url, params=params, follow_redirects=True)
    if r.status_code == 404:
        raise FetchError(f"404 Not Found: {url}")
    if r.status_code >= 400:
        raise FetchError(f"HTTP {r.status_code} from {url}")
    return r.json()


def safe_get(url: str, timeout: float = 20.0, max_redirects: int = 5) -> httpx.Response:
    """GET an untrusted URL, checking every redirect hop and capping the body size.

    Known gap: the address is checked, then httpx resolves the name again to
    connect, so a hostile DNS server could answer differently the second time
    (DNS rebinding). Acceptable for a personal tool; see docs/SECURITY.md.
    """
    with client(timeout) as c:
        for _ in range(max_redirects + 1):
            assert_public_url(url)
            with c.stream("GET", url) as r:
                if r.is_redirect and "location" in r.headers:
                    url = urljoin(url, r.headers["location"])
                    continue
                body = bytearray()
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise FetchError(f"response too large from {url}")
            return httpx.Response(r.status_code, headers=r.headers, content=bytes(body),
                                  request=r.request)
    raise FetchError(f"too many redirects fetching {url}")


def html_to_text(html: str, max_chars: int = 20000) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template"]):
        tag.decompose()
    for br in soup.find_all(["br", "p", "li", "h1", "h2", "h3", "h4", "div", "tr"]):
        br.append("\n")
    text = soup.get_text(" ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    out = "\n".join(line for line in lines if line)
    return out[:max_chars]


def extract_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Return (absolute_url, anchor_text) pairs."""
    soup = BeautifulSoup(html or "", "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        out.append((urljoin(base_url, href), " ".join(a.get_text(" ").split())))
    return out
