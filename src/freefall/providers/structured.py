"""One-shot completions using the same message encoders as streaming."""
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

from ..config import Config, split_spec
from ..redact import redact
from . import VENDORS, _http, anthropic, gemini, get_provider, openai_compatible, openai_responses, presets
from .base import Frame, Message, ProviderError


@dataclass(frozen=True)
class CompletionResult:
    text: str
    parsed_json: dict[str, Any] | None
    provider_id: str
    model: str
    latency_ms: float
    usage: dict[str, int]


def _unfence(raw: str) -> str:
    return re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw, flags=re.I).strip()


def _first_object(raw: str) -> str:
    start = raw.find("{")
    if start >= 0:
        depth = 0
        quoted = escaped = False
        for i in range(start, len(raw)):
            char = raw[i]
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted:
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        return raw[start:i + 1]
    return ""


def _reject_constant(_: str) -> None:
    raise ValueError


def extract_json_object(raw: str) -> dict[str, Any]:
    raw = _unfence(raw)
    try:
        try:
            value = json.loads(raw, parse_constant=_reject_constant)
        except ValueError:
            value = json.loads(_first_object(raw), parse_constant=_reject_constant)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise ProviderError("invalid JSON object in model response")


_JSON = "Return exactly one valid JSON object. No Markdown, code fences or extra text."


def _request(protocol, model, messages, images, limit, key, formatted, retry):
    if protocol == "gemini":
        thinking = None if retry else gemini.default_thinking(model)
        body = gemini.build_payload(messages, images, limit, thinking)
        if formatted:
            body["generationConfig"]["responseMimeType"] = "application/json"
        return f"/models/{model.removeprefix('models/')}:generateContent", {"x-goog-api-key": key}, body
    if protocol == "anthropic":
        body = anthropic.build_payload(model, messages, images, limit)
        body["stream"] = False
        if formatted:
            body["messages"].append({"role": "assistant", "content": "{"})
        return "/messages", {"x-api-key": key, "anthropic-version": anthropic.API_VERSION}, body

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if protocol == "openai-responses":
        body = {"model": model, "input": openai_responses.inputs(messages, images),
                "stream": False, "store": False, "max_output_tokens": limit}
        if formatted:
            body["text"] = {"format": {"type": "json_object"}}
        return "/responses", headers, body

    body = openai_compatible.build_payload(model, messages, images, limit)
    body["stream"] = False
    body.pop("stream_options", None)
    if "reasoner" in model.lower():
        body.pop("temperature", None)
    if formatted:
        body["response_format"] = {"type": "json_object"}
    return "/chat/completions", headers, body


def _response_text(protocol: str, data: dict) -> str:
    if protocol == "gemini":
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if protocol == "anthropic":
        return "".join(p["text"] for p in data["content"] if p.get("type") == "text")
    if protocol == "openai-responses":
        return data.get("output_text") or "".join(
            p.get("text", "") for item in data["output"] for p in item.get("content", [])
        )
    return data["choices"][0]["message"]["content"]


async def _complete(spec: str, config: Config, messages: list[Message], images: Sequence[Frame],
                    max_tokens: int, timeout_s: float, strict: bool) -> CompletionResult:
    start = time.monotonic()
    vendor, model = split_spec(spec)
    if strict:
        system = [m for m in messages if m.role == "system"]
        messages = [*system, Message("system", _JSON), *(m for m in messages if m.role != "system")]
    try:
        preset, model = presets.resolve_spec(spec, vision=bool(images))
    except ValueError:
        if vendor not in VENDORS:
            raise ProviderError(f"unknown provider {vendor!r}") from None
        preset = None

    if preset is None or preset.protocol == "chatgpt":
        provider = get_provider(spec, config)
        text = "".join([chunk async for chunk in provider.stream(messages, images=images, max_tokens=max_tokens)])
        return CompletionResult(text, extract_json_object(text) if strict else None,
                                presets.canonical_vendor(vendor), model or getattr(provider, "model", "default"),
                                (time.monotonic() - start) * 1000, {})

    base = config.base_url(vendor)
    if not base:
        raise ProviderError(f"no base URL for {preset.id}")
    key = config.api_key(vendor)
    if preset.requires_key and not key:
        raise ProviderError(f"no API key for {preset.id} (set {preset.env_var})")
    if images and not preset.supports_images:
        images = ()
        note = "Screenshots omitted because this model is text-only."
        messages = list(messages)
        for idx in range(len(messages) - 1, -1, -1):
            if messages[idx].role == "user":
                prev = messages[idx].content
                messages[idx] = Message("user", f"{prev}\n\n{note}" if prev else note)
                break
        else:
            messages.append(Message("user", note))

    protocol = preset.protocol
    client = _http.client(base)
    parsed = None
    text = ""
    usage: dict[str, int] = {}
    for retry in (False, True):
        formatted = strict and not retry
        suffix, headers, body = _request(protocol, model, messages, images, max_tokens, key, formatted, retry)
        endpoint = base if suffix == "/chat/completions" and base.endswith("/chat/completions") else base + suffix
        try:
            response = await client.post(endpoint, headers=headers, json=body,
                                         timeout=timeout_s, follow_redirects=False)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError) as exc:
            raise ProviderError(redact(str(exc), [key] if key else [])[:400]) from None
        if response.status_code == 400 and not retry and (formatted or protocol == "gemini"):
            continue
        if not response.is_success:
            detail = _http._safe_error_text(response.content)
            raise ProviderError(f"HTTP {response.status_code} from {preset.id}: {detail}")
        try:
            data = response.json()
            text = _response_text(protocol, data)
            if not isinstance(text, str) or not text.strip():
                raise ValueError
            raw_usage = data.get("usage") or data.get("usageMetadata") or {}
            usage = {k: v for k, v in raw_usage.items() if type(v) is int}
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            if formatted and not retry:
                continue
            raise ProviderError(f"invalid response from {preset.id}") from None
        if formatted and protocol == "anthropic":
            text = _unfence(text)
            if text.startswith(('"', '}')):
                text = "{" + text
        if strict:
            try:
                parsed = extract_json_object(text)
            except ProviderError:
                if formatted and not retry:
                    continue
                raise
        break
    return CompletionResult(text, parsed, preset.id, model, (time.monotonic() - start) * 1000, usage)


async def complete_text(spec: str, config: Config, messages: list[Message], *,
                        images: Sequence[Frame] = (), max_tokens: int = 800,
                        timeout_s: float = 30.0) -> CompletionResult:
    return await _complete(spec, config, messages, images, max_tokens, timeout_s, False)


async def complete_json(spec: str, config: Config, messages: list[Message], *,
                        images: Sequence[Frame] = (), max_tokens: int = 400,
                        timeout_s: float = 15.0) -> CompletionResult:
    return await _complete(spec, config, messages, images, max_tokens, timeout_s, True)


async def ping_provider(spec: str, config: Config, *, timeout_s: float = 8.0) -> tuple[bool, float, str]:
    start = time.monotonic()
    try:
        res = await complete_text(spec, config, [Message("user", "Reply with ok")],
                                  max_tokens=8, timeout_s=timeout_s)
        return True, res.latency_ms, f"{res.provider_id}:{res.model} ok"
    except Exception as exc:
        return False, (time.monotonic() - start) * 1000, redact(str(exc))[:200]
