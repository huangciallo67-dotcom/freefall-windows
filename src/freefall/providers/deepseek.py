"""DeepSeek API provider (deepseek-chat / deepseek-reasoner).

Uses DeepSeek's OpenAI-compatible Chat Completions SSE endpoint. Because
DeepSeek's official chat/reasoner models are text-only, screenshots passed by
the planner or structured decider are summarized as a short text note instead
of invalid `image_url` blocks.
"""
from __future__ import annotations

from typing import AsyncIterator, Sequence

from ..redact import redact
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec


def _build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    out: list[dict[str, str]] = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        note = (
            f"[Note: {len(images)} screenshot frame(s) were attached "
            f"({', '.join(f'{f.width}x{f.height}' for f in images)}), "
            "but this text-only DeepSeek model evaluates the accompanying text and UI context.]"
        )
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": note})
        else:
            out[-1]["content"] = f"{out[-1]['content']}\n\n{note}" if out[-1]["content"] else note

    payload: dict = {
        "model": model,
        "messages": out,
        "stream": True,
        "max_tokens": max_tokens,
        "stream_options": {"include_usage": True},
    }
    if "reasoner" not in model.lower():
        payload["temperature"] = 0.2
    return payload


class DeepSeekProvider:
    supports_images = False
    supports_audio_in = False
    coordinate_space = "pixels"
    vendor = "deepseek"

    def __init__(self, model: str, api_key: str | None, base_url: str):
        self.model = model or "deepseek-chat"
        self.name = f"deepseek:{self.model}"
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self.timing = StreamTiming()

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError(
                "DEEPSEEK_API_KEY is not set. Set it via `setx DEEPSEEK_API_KEY sk-...` "
                "or in ~/.gemini/config/deepseek.env."
            )
        return {
            "content-type": "application/json",
            "authorization": f"Bearer {self._key}",
        }

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError("no base URL for deepseek")
        self.timing = StreamTiming()
        endpoint = (
            self.base_url
            if self.base_url.endswith("/chat/completions")
            else f"{self.base_url}/chat/completions"
        )
        async for ev in sse_json(
            endpoint,
            headers=self.headers(),
            payload=_build_payload(self.model, messages, images, max_tokens),
            timing=self.timing,
            base_url=self.base_url,
        ):
            if "error" in ev:
                err = ev["error"]
                msg = err.get("message", "") if isinstance(err, dict) else str(err)
                raise ProviderError(f"deepseek error: {redact(msg)[:200]}")
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if text:
                    self.timing.mark_token()
                    yield text
            usage = ev.get("usage")
            if usage:
                self.timing.input_tokens = usage.get("prompt_tokens")
                self.timing.output_tokens = usage.get("completion_tokens")
        self.timing.mark_done()


def create(model: str, config) -> DeepSeekProvider:
    return DeepSeekProvider(model or "deepseek-chat", config.api_key("deepseek"), config.base_url("deepseek"))
