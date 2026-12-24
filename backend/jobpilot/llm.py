"""Model clients for the two roles the pipeline uses.

* ``cheap`` - high-volume, low-stakes work: search terms, job extraction from
  free text, match scoring, company summaries.
* ``smart`` - low-volume, quality-sensitive work: tailoring the resume, cover
  letters, answering custom application questions.

Each role can point at a different provider:

* ``ollama``    - self-hosted (default). No account, no key.
* ``openai``    - any OpenAI-compatible server: llama.cpp, vLLM, LM Studio,
                  or a hosted API.
* ``anthropic`` - Claude API (optional, needs ANTHROPIC_API_KEY).

The clients talk plain HTTP through httpx: no vendor SDKs to keep patched.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Protocol

import httpx

from .config import ModelConfig, get_settings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    name: str

    def complete(self, system: str, prompt: str, *, json_schema: dict | None = None,
                 json_mode: bool = False, max_tokens: int = 2048) -> str: ...


_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def strip_thinking(text: str) -> str:
    return _THINK_RE.sub("", text).strip()


def extract_json(text: str) -> Any:
    """Parse JSON from model output, tolerating code fences and surrounding prose."""
    text = strip_thinking(text)
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Fall back to the first balanced {...} or [...] block.
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        while start != -1:
            depth, in_str, esc = 0, False, False
            for i in range(start, len(text)):
                ch = text[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(text[start:i + 1])
                        except json.JSONDecodeError:
                            break
            start = text.find(opener, start + 1)
    raise LLMError(f"model did not return valid JSON: {text[:300]!r}")


def complete_json(llm: LLM, system: str, prompt: str, *, schema: dict | None = None,
                  max_tokens: int = 2048, retries: int = 1) -> Any:
    """Ask for JSON and parse it, retrying once with a corrective nudge."""
    last_err: Exception | None = None
    attempt_prompt = prompt
    for _ in range(retries + 1):
        raw = llm.complete(system, attempt_prompt, json_schema=schema, json_mode=True,
                           max_tokens=max_tokens)
        try:
            return extract_json(raw)
        except LLMError as e:
            last_err = e
            attempt_prompt = (prompt + "\n\nYour previous reply was not valid JSON. "
                              "Reply with ONLY one JSON value, no prose, no code fences.")
    raise LLMError(str(last_err))


class OllamaClient:
    def __init__(self, cfg: ModelConfig, base_url: str, timeout: float, num_ctx: int):
        self.cfg, self.base_url, self.timeout, self.num_ctx = cfg, base_url, timeout, num_ctx
        self.name = f"ollama:{cfg.model}"

    def complete(self, system: str, prompt: str, *, json_schema: dict | None = None,
                 json_mode: bool = False, max_tokens: int = 2048) -> str:
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": prompt}],
            "stream": False,
            "options": {"temperature": self.cfg.temperature, "num_ctx": self.num_ctx,
                        "num_predict": max_tokens},
        }
        if json_schema:
            body["format"] = json_schema
        elif json_mode:
            body["format"] = "json"
        if self.cfg.disable_thinking:
            body["think"] = False
        try:
            r = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout)
        except httpx.HTTPError as e:
            raise LLMError(f"cannot reach Ollama at {self.base_url}: {e}") from e
        if r.status_code == 400 and "think" in r.text and "think" in body:
            body.pop("think")  # model/older server without thinking support
            r = httpx.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout)
        if r.status_code == 404:
            raise LLMError(f"Ollama model {self.cfg.model!r} not found; run "
                           f"`docker compose exec ollama ollama pull {self.cfg.model}`")
        if r.status_code >= 400:
            raise LLMError(f"Ollama error {r.status_code}: {r.text[:300]}")
        return strip_thinking(r.json()["message"]["content"])


class AnthropicClient:
    def __init__(self, cfg: ModelConfig, api_key: str, base_url: str, timeout: float):
        if not api_key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        self.cfg, self.api_key, self.base_url, self.timeout = cfg, api_key, base_url, timeout
        self.name = f"anthropic:{cfg.model}"

    def complete(self, system: str, prompt: str, *, json_schema: dict | None = None,
                 json_mode: bool = False, max_tokens: int = 2048) -> str:
        if json_schema or json_mode:
            prompt += "\n\nRespond with only a single JSON value and nothing else."
            if json_schema:
                prompt += f"\nIt must match this JSON schema:\n{json.dumps(json_schema)}"
        body = {
            "model": self.cfg.model,
            "max_tokens": max_tokens,
            "temperature": self.cfg.temperature,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        try:
            r = httpx.post(f"{self.base_url}/v1/messages", json=body, headers=headers,
                           timeout=self.timeout)
        except httpx.HTTPError as e:
            raise LLMError(f"cannot reach Anthropic API: {e}") from e
        if r.status_code >= 400:
            raise LLMError(f"Anthropic error {r.status_code}: {r.text[:300]}")
        parts = r.json().get("content", [])
        return "".join(p.get("text", "") for p in parts if p.get("type") == "text")


class OpenAICompatClient:
    def __init__(self, cfg: ModelConfig, base_url: str, api_key: str, timeout: float):
        self.cfg, self.base_url, self.api_key, self.timeout = cfg, base_url, api_key, timeout
        self.name = f"openai:{cfg.model}"

    def complete(self, system: str, prompt: str, *, json_schema: dict | None = None,
                 json_mode: bool = False, max_tokens: int = 2048) -> str:
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": prompt}],
            "temperature": self.cfg.temperature,
            "max_tokens": max_tokens,
        }
        if json_schema or json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            r = httpx.post(f"{self.base_url}/chat/completions", json=body, headers=headers,
                           timeout=self.timeout)
            if r.status_code == 400 and "response_format" in body:
                body.pop("response_format")  # server doesn't support JSON mode
                r = httpx.post(f"{self.base_url}/chat/completions", json=body,
                               headers=headers, timeout=self.timeout)
        except httpx.HTTPError as e:
            raise LLMError(f"cannot reach {self.base_url}: {e}") from e
        if r.status_code >= 400:
            raise LLMError(f"OpenAI-compatible error {r.status_code}: {r.text[:300]}")
        return strip_thinking(r.json()["choices"][0]["message"]["content"] or "")


_overrides: dict[str, LLM] = {}


def set_llm_override(role: str, client: LLM | None) -> None:
    """Tests use this to plug in fakes."""
    if client is None:
        _overrides.pop(role, None)
    else:
        _overrides[role] = client


def get_llm(role: str) -> LLM:
    if role in _overrides:
        return _overrides[role]
    s = get_settings()
    cfg = s.smart if role == "smart" else s.cheap
    if cfg.provider == "ollama":
        num_ctx = int(os.environ.get(
            "SMART_NUM_CTX" if role == "smart" else "CHEAP_NUM_CTX",
            "16384" if role == "smart" else "8192"))
        return OllamaClient(cfg, s.ollama_base_url, s.llm_timeout_s, num_ctx)
    if cfg.provider == "anthropic":
        return AnthropicClient(cfg, s.anthropic_api_key, s.anthropic_base_url, s.llm_timeout_s)
    if cfg.provider == "openai":
        return OpenAICompatClient(cfg, s.openai_base_url, s.openai_api_key, s.llm_timeout_s)
    raise LLMError(f"unknown provider {cfg.provider!r} for role {role}")


def describe_models() -> dict[str, str]:
    s = get_settings()
    return {"cheap": f"{s.cheap.provider}:{s.cheap.model}",
            "smart": f"{s.smart.provider}:{s.smart.model}",
            "research": s.research_role}
