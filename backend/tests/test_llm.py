"""Model clients: request shape for each provider and tolerant JSON parsing."""
import json

import httpx
import pytest

from jobpilot import llm
from jobpilot.config import ModelConfig


@pytest.mark.parametrize("raw,expected", [
    ('{"a": 1}', {"a": 1}),
    ('```json\n{"a": 1}\n```', {"a": 1}),
    ('<think>hmm {"no": 0}</think>Sure! {"a": "x}y"} hope that helps', {"a": "x}y"}),
    ('Here: [1, 2]', [1, 2]),
])
def test_extract_json(raw, expected):
    assert llm.extract_json(raw) == expected


def test_extract_json_failure():
    with pytest.raises(llm.LLMError):
        llm.extract_json("no json here")


def test_complete_json_retries_once():
    replies = iter(["sorry, can't", '{"ok": true}'])

    class Flaky:
        name = "flaky"

        def complete(self, system, prompt, **kw):
            return next(replies)
    assert llm.complete_json(Flaky(), "s", "p") == {"ok": True}


def _capture(monkeypatch, response_json, status=200):
    sent = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(url=url, json=json, headers=headers or {})
        return httpx.Response(status, json=response_json, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake_post)
    return sent


def test_ollama_request(monkeypatch):
    sent = _capture(monkeypatch, {"message": {"content": "<think>x</think>{\"a\":1}"}})
    c = llm.OllamaClient(ModelConfig("ollama", "qwen3:4b"), "http://ollama:11434", 30, 8192)
    out = c.complete("sys", "hi", json_schema={"type": "object"})
    assert out == '{"a":1}'
    body = sent["json"]
    assert sent["url"] == "http://ollama:11434/api/chat" and body["think"] is False
    assert body["format"] == {"type": "object"} and body["options"]["num_ctx"] == 8192
    assert body["messages"][0] == {"role": "system", "content": "sys"}


def test_ollama_missing_model_message(monkeypatch):
    _capture(monkeypatch, {"error": "model not found"}, status=404)
    c = llm.OllamaClient(ModelConfig("ollama", "qwen3:14b"), "http://ollama:11434", 30, 8192)
    with pytest.raises(llm.LLMError, match="ollama pull qwen3:14b"):
        c.complete("s", "p")


def test_anthropic_request(monkeypatch):
    sent = _capture(monkeypatch, {"content": [{"type": "text", "text": '{"a": 2}'}]})
    c = llm.AnthropicClient(ModelConfig("anthropic", "claude-haiku-5-5"), "sk-test", "https://api.anthropic.com", 30)
    assert json.loads(c.complete("sys", "hi", json_mode=True)) == {"a": 2}
    assert sent["url"] == "https://api.anthropic.com/v1/messages"
    assert sent["headers"]["x-api-key"] == "sk-test" and sent["json"]["system"] == "sys"
    assert "only a single JSON value" in sent["json"]["messages"][0]["content"]


def test_anthropic_needs_key():
    with pytest.raises(llm.LLMError):
        llm.AnthropicClient(ModelConfig("anthropic", "m"), "", "https://api.anthropic.com", 30)


def test_openai_compatible_request(monkeypatch):
    sent = _capture(monkeypatch, {"choices": [{"message": {"content": "hello"}}]})
    c = llm.OpenAICompatClient(ModelConfig("openai", "local"), "http://llama:8080/v1", "", 30)
    assert c.complete("s", "p", json_mode=True) == "hello"
    assert sent["url"] == "http://llama:8080/v1/chat/completions"
    assert sent["json"]["response_format"] == {"type": "json_object"} and "Authorization" not in sent["headers"]


def test_get_llm_by_role(monkeypatch):
    from .conftest import settings_with
    settings_with(cheap=ModelConfig("ollama", "small"), smart=ModelConfig("openai", "big"))
    assert llm.get_llm("cheap").name == "ollama:small"
    assert llm.get_llm("smart").name == "openai:big"
    settings_with()
