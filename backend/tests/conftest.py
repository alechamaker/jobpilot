"""Shared fixtures.

Tests run against a real Postgres (TEST_DATABASE_URL). With docker compose:
``docker compose --profile test run --rm tests``. Locally: point
TEST_DATABASE_URL at any scratch database; the schema is dropped and rebuilt.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from typing import Any, Callable

import httpx
import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@localhost/jobpilot_test?host=/tmp")
os.environ["DATABASE_URL"] = TEST_DB
os.environ.setdefault("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
os.environ.setdefault("DISCOVERY_INTERVAL_MINUTES", "0")

from jobpilot import db, llm, net  # noqa: E402
from jobpilot.config import load_settings, override_settings  # noqa: E402

TABLES = ["job_events", "notifications", "packets", "jobs", "companies", "boards", "resumes",
          "tasks", "app_state"]


@pytest.fixture(scope="session", autouse=True)
def _database():
    override_settings(load_settings())
    import psycopg
    with psycopg.connect(TEST_DB, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")
    db.init_pool(TEST_DB)
    db.migrate()
    yield
    db.close_pool()


@pytest.fixture(autouse=True)
def clean_db():
    with db.connect() as conn:
        conn.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        conn.execute("UPDATE profile SET data = '{}'::jsonb")
    yield


@pytest.fixture
def conn():
    with db.connect() as c:
        yield c


# --- fake models -------------------------------------------------------------

class FakeLLM:
    """Answers by regex on the prompt. Each rule: (pattern, str | dict | callable)."""

    def __init__(self, name: str = "fake", rules: list[tuple[str, Any]] | None = None):
        self.name = f"fake:{name}"
        self.rules = list(rules or [])
        self.calls: list[tuple[str, str]] = []

    def on(self, pattern: str, reply: Any) -> "FakeLLM":
        self.rules.append((pattern, reply))
        return self

    def complete(self, system, prompt, *, json_schema=None, json_mode=False, max_tokens=2048):
        self.calls.append((system, prompt))
        for pattern, reply in self.rules:
            if re.search(pattern, system + "\n" + prompt, re.S | re.I):
                if callable(reply):
                    reply = reply(system, prompt)
                return reply if isinstance(reply, str) else json.dumps(reply)
        raise AssertionError(f"FakeLLM {self.name}: no rule for prompt: {prompt[:200]}")


@pytest.fixture
def cheap():
    f = FakeLLM("cheap")
    llm.set_llm_override("cheap", f)
    yield f
    llm.set_llm_override("cheap", None)


@pytest.fixture
def smart():
    f = FakeLLM("smart")
    llm.set_llm_override("smart", f)
    yield f
    llm.set_llm_override("smart", None)


# --- HTTP mocking --------------------------------------------------------------

class Router:
    def __init__(self):
        self.routes: list[tuple[str, Callable[[httpx.Request], httpx.Response]]] = []
        self.requests: list[httpx.Request] = []

    def add(self, url_regex: str, *, json_body: Any = None, text: str | None = None,
            status: int = 200, headers: dict | None = None):
        def handler(_req):
            if json_body is not None:
                return httpx.Response(status, json=json_body, headers=headers)
            return httpx.Response(status, text=text or "",
                                  headers={"content-type": "text/html", **(headers or {})})
        self.routes.append((url_regex, handler))
        return self

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        for pattern, handler in self.routes:
            if re.search(pattern, url):
                return handler(request)
        return httpx.Response(404, text=f"no mock for {url}")


@pytest.fixture
def http():
    router = Router()
    net.set_transport(httpx.MockTransport(router))
    yield router
    net.set_transport(None)


# --- sample data -----------------------------------------------------------------

RESUME_TEXT = """Jane Doe
jane@example.com | +1 555 0100 | New York, NY | linkedin.com/in/janedoe
Backend engineer with 6 years building payment systems in Python and Go.
Experience
Senior Software Engineer, Paylane (2021-2025)
- Built a ledger service in Go handling 40M transactions/day
- Cut p99 latency by 35% by redesigning the Postgres schema
Software Engineer, Shopwise (2018-2021)
- Built Django APIs used by 2M customers
Skills: Python, Go, PostgreSQL, Kafka, Kubernetes, AWS
Education: B.S. Computer Science, State University, 2018
"""

DIGEST = {
    "name": "Jane Doe", "headline": "Backend engineer, 6 yrs, Python/Go, payments",
    "summary": "Backend engineer focused on payments.", "seniority": "senior",
    "years_experience": 6, "recent_titles": ["Senior Software Engineer", "Software Engineer"],
    "core_skills": ["Python", "Go", "PostgreSQL", "Kafka"], "domains": ["payments"],
    "employers": ["Paylane", "Shopwise"], "education": "B.S. CS",
    "search_terms": ["backend engineer", "software engineer", "platform engineer"],
}

PROFILE = {
    "full_name": "Jane Doe", "email": "jane@example.com", "phone": "+1 555 0100",
    "location": "New York, NY", "linkedin": "https://linkedin.com/in/janedoe",
    "github": "https://github.com/janedoe", "target_titles": ["backend engineer"],
    "locations": ["new york", "nyc"], "min_score": 70, "max_job_age_days": 0,
}


@pytest.fixture
def setup_candidate(conn):
    """Profile + an analysed resume, ready for discovery and tailoring."""
    from jobpilot import repo
    repo.save_profile(conn, PROFILE)
    rid = repo.add_resume(conn, "resume.pdf", "pdf", b"%PDF-fake", RESUME_TEXT)
    repo.set_resume_digest(conn, rid, DIGEST, DIGEST["search_terms"])
    conn.commit()
    return rid


def settings_with(**kw):
    """Install settings with some fields replaced."""
    s = replace(load_settings(), **kw)
    override_settings(s)
    return s
