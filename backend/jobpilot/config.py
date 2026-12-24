"""Runtime configuration, read once from environment variables.

Everything the stack needs is configured with env vars (see `.env.example`).
User-facing preferences (target roles, contact details, job boards) live in
the database instead and are edited from the dashboard's Settings page.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw not in (None, "") else default


def _list(name: str, default: str) -> list[str]:
    return [p.strip() for p in os.environ.get(name, default).split(",") if p.strip()]


@dataclass(frozen=True)
class ModelConfig:
    """One model "role" (cheap or smart): which provider and which model."""

    provider: str  # ollama | anthropic | openai
    model: str
    disable_thinking: bool = True  # send think=false to Ollama (Qwen3 etc.)
    temperature: float = 0.2


@dataclass(frozen=True)
class Settings:
    database_url: str
    cheap: ModelConfig
    smart: ModelConfig
    research_role: str  # which role summarises company sites: cheap | smart
    ollama_base_url: str
    anthropic_api_key: str
    anthropic_base_url: str
    openai_base_url: str
    openai_api_key: str
    llm_timeout_s: int
    discovery_interval_min: int
    worker_poll_s: float
    data_dir: str
    browser_executable: str  # empty = Playwright's bundled Chromium
    browser_headless: bool
    allowed_hosts: list[str] = field(default_factory=list)
    dashboard_password: str = ""
    http_user_agent: str = "jobpilot/1.0 (personal job search tool)"


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://jobpilot:jobpilot@localhost:5432/jobpilot"
        ),
        cheap=ModelConfig(
            provider=os.environ.get("CHEAP_PROVIDER", "ollama"),
            model=os.environ.get("CHEAP_MODEL", "qwen3:4b"),
            disable_thinking=_bool("CHEAP_DISABLE_THINKING", True),
            temperature=float(os.environ.get("CHEAP_TEMPERATURE", "0.1")),
        ),
        smart=ModelConfig(
            provider=os.environ.get("SMART_PROVIDER", "ollama"),
            model=os.environ.get("SMART_MODEL", "qwen3:14b"),
            disable_thinking=_bool("SMART_DISABLE_THINKING", True),
            temperature=float(os.environ.get("SMART_TEMPERATURE", "0.4")),
        ),
        research_role=os.environ.get("RESEARCH_MODEL_ROLE", "cheap"),
        ollama_base_url=os.environ.get("OLLAMA_BASE_URL", "http://ollama:11434").rstrip("/"),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        anthropic_base_url=os.environ.get(
            "ANTHROPIC_BASE_URL", "https://api.anthropic.com"
        ).rstrip("/"),
        openai_base_url=os.environ.get("OPENAI_BASE_URL", "http://localhost:8000/v1").rstrip("/"),
        openai_api_key=os.environ.get("OPENAI_API_KEY", ""),
        llm_timeout_s=_int("LLM_TIMEOUT_SECONDS", 600),
        discovery_interval_min=_int("DISCOVERY_INTERVAL_MINUTES", 360),
        worker_poll_s=float(os.environ.get("WORKER_POLL_SECONDS", "3")),
        data_dir=os.environ.get("DATA_DIR", "/data"),
        browser_executable=os.environ.get("BROWSER_EXECUTABLE", ""),
        browser_headless=_bool("BROWSER_HEADLESS", True),
        allowed_hosts=_list("ALLOWED_HOSTS", "localhost,127.0.0.1"),
        dashboard_password=os.environ.get("DASHBOARD_PASSWORD", ""),
    )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings


def override_settings(s: Settings | None) -> None:
    """Used by tests."""
    global _settings
    _settings = s
