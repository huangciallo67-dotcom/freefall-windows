import asyncio
import json

import httpx
import pytest

from freefall.config import Config
from freefall.providers import Frame, Message, ProviderError, _http
from freefall.providers.presets import resolve_preset
from freefall.providers.structured import complete_json, complete_text, extract_json_object, ping_provider
from freefall.secrets import MemorySecretStore, set_default_secret_store

MESSAGES = [Message("user", "test")]
FENCE = chr(96) * 3
OBJ = '{"a":1}'


def test_extract():
    value = {"nested": {"quoted": '"} {\\'}}
    assert extract_json_object("prefix " + json.dumps(value) + " {}") == value
    assert extract_json_object(FENCE + "json\n" + OBJ + "\n" + FENCE) == {"a": 1}
    for bad in ['{"x":NaN}', "null", "[{}]", "secret {", "secret {invalid}"]:
        with pytest.raises(ProviderError, match="^invalid JSON object in model response$"):
            extract_json_object(bad)


@pytest.fixture(params=["qwen", "openai", "anthropic", "gemini"])
def endpoint(request, monkeypatch):
    name = request.param
    monkeypatch.setenv(resolve_preset(name).env_var, "test-api-value")
    calls = []

    def install(reply, reject=False):
        def handler(req):
            body = json.loads(req.content)
            calls.append(body)
            assert req.method == "POST"
            assert req.url.path.endswith({"qwen": "/chat/completions", "openai": "/responses",
                                          "anthropic": "/messages", "gemini": ":generateContent"}[name])
            if reject and len(calls) == 1:
                return httpx.Response(400)
            if name == "gemini":
                assert req.headers["x-goog-api-key"] == "test-api-value"
                parts = [{"thought": True, "text": "hidden"}, {"text": reply}]
                data = {"candidates": [{"content": {"parts": parts}}]}
            elif name == "anthropic":
                assert req.headers["anthropic-version"] == "2023-06-01"
                assert req.headers["x-api-key"] == "test-api-value"
                data = {"content": [{"type": "thinking"}, {"type": "text", "text": reply}]}
            elif name == "openai":
                assert body["store"] is False
                data = {"output": [{"content": [{"text": reply}]}]}
            else:
                data = {"choices": [{"message": {"content": reply}}]}
            if name != "gemini":
                assert body["stream"] is False
            return httpx.Response(200, json={**data, "usage": {"tokens": 1}})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(_http, "client", lambda base: client)

    return name, calls, install


def test_text_ping(endpoint):
    name, calls, install = endpoint
    install("ok")
    res = asyncio.run(complete_text(name, Config(), MESSAGES, images=[Frame(b"jpg", 1, 1, 0)]))
    assert res.text == "ok" and res.usage == {"tokens": 1} and res.parsed_json is None
    assert "anBn" in json.dumps(calls[0])
    ok, ms, detail = asyncio.run(ping_provider(name, Config()))
    assert ok and ms >= 0 and detail.endswith(" ok")
    assert "Reply with ok" in json.dumps(calls[-1])


@pytest.mark.parametrize("reject", [True, False])
def test_json(endpoint, reject):
    name, calls, install = endpoint
    install(OBJ[1:] if name == "anthropic" and not reject else FENCE + "json\n" + OBJ + "\n" + FENCE, reject)
    res = asyncio.run(complete_json(name, Config(), MESSAGES))
    assert res.parsed_json == {"a": 1}
    assert len(calls) == 1 + int(reject)
    for i, body in enumerate(calls):
        assert "JSON object" in json.dumps(body)
        if name == "qwen":
            assert body.get("response_format") == (None if i else {"type": "json_object"})
        elif name == "openai":
            assert body.get("text") == (None if i else {"format": {"type": "json_object"}})
        elif name == "anthropic":
            assert (body["messages"][-1]["content"] == "{") == (i == 0)
        else:
            assert body["generationConfig"].get("responseMimeType") == (None if i else "application/json")
            if i:
                assert "thinkingConfig" not in body["generationConfig"]


def test_missing_key(monkeypatch):
    monkeypatch.setattr(_http, "client", lambda base: pytest.fail("premature connection"))
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        asyncio.run(complete_text("openai", Config(key_envs={}), MESSAGES))


@pytest.mark.parametrize("network", [False, True])
def test_error(monkeypatch, network):
    secret = "opaque-dpapi-credential"
    store = MemorySecretStore()
    store.set("GROQ_API_KEY", secret)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    def handler(req):
        if network:
            raise httpx.ConnectError(secret)
        return httpx.Response(401, json={"error": {"message": secret}})

    monkeypatch.setattr(_http, "client", lambda base: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    set_default_secret_store(store)
    try:
        ok, _, detail = asyncio.run(ping_provider("groq", Config()))
        assert not ok and secret not in detail and "[redacted]" in detail
    finally:
        set_default_secret_store(None)
