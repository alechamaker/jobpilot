"""Postgres connection pool and a tiny, transparent migration runner."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from importlib import resources
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import get_settings

log = logging.getLogger(__name__)

_pool: ConnectionPool | None = None
_MIGRATION_LOCK = 7_715_001  # arbitrary advisory-lock id


def init_pool(dsn: str | None = None, *, min_size: int = 1, max_size: int = 8) -> ConnectionPool:
    global _pool
    if _pool is not None:
        return _pool
    _pool = ConnectionPool(
        dsn or get_settings().database_url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"row_factory": dict_row, "autocommit": False},
        open=True,
    )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    """A pooled connection inside a transaction: commits on success, rolls back on error."""
    pool = init_pool()
    with pool.connection() as conn:
        yield conn


def _migration_files() -> list[tuple[int, str, str]]:
    pkg = resources.files("jobpilot") / "migrations"
    out = []
    for entry in pkg.iterdir():
        if entry.name.endswith(".sql"):
            version = int(entry.name.split("_", 1)[0])
            out.append((version, entry.name, entry.read_text()))
    return sorted(out)


def migrate(conn: psycopg.Connection | None = None) -> list[str]:
    """Apply any unapplied migrations/NNN_*.sql files, in order. Safe to run concurrently."""
    applied: list[str] = []

    def _run(c: psycopg.Connection) -> None:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
        c.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version int PRIMARY KEY, name text NOT NULL,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["version"] for r in c.execute("SELECT version FROM schema_migrations").fetchall()}
        for version, name, sql in _migration_files():
            if version in done:
                continue
            log.info("applying migration %s", name)
            c.execute(sql)
            c.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, name)
            )
            applied.append(name)

    if conn is not None:
        _run(conn)
    else:
        with connect() as c:
            _run(c)
    return applied
