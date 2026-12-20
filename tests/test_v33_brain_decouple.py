import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from freefall import cli
from freefall.agents import controller, text_planner as planner
from freefall.agents.session_memory import Turn
from freefall.config import Config
from freefall.providers import structured


@pytest.fixture
def config(monkeypatch):
    for suffix in ("MODEL", "API_KEY", "BASE_URL"):
        monkeypatch.delenv("FREEFALL_SLOW_" + suffix, raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(Config, "api_key", lambda self, vendor: None)
    monkeypatch.setattr(Config, "api_key_source", lambda self, vendor: None)
    return Config()


@pytest.mark.parametrize("vendor", ["anthropic", "gemini", "openai", "ollama"])
def test_text_only(config, monkeypatch, vendor):
    config.planner_provider = vendor + ":test"
    secret = "private-test-credential"
    if vendor != "ollama":
        config.api_key = lambda name: secret if name == vendor else None
    else:
        secret = "visible"
        monkeypatch.setattr(config, "base_url", lambda _: "http://localhost:11434/v1")
    assert planner.has_credentials(config)
    raw = '{"action":"done","action":"done"}'
    complete = AsyncMock(return_value=SimpleNamespace(text=raw))
    monkeypatch.setattr(structured, "complete_json", complete)
    request = httpx.Request("POST", "http://localhost")
    post = Mock(side_effect=[httpx.Response(400, request=request), httpx.Response(
        200, request=request, json={"choices": [{"message": {"content": raw}}]})])
    monkeypatch.setattr(httpx, "post", post)
    view = planner.Observation(987654, secret, (123456,) * 4,
                               (SimpleNamespace(text=secret, bbox=(123456,) * 4, image=b"image"),), "app")
    turns = (Turn(secret, "", "", "", 1.0),)
    assert planner.request(config, turns, view) == raw
    with pytest.raises(planner.InvalidAction) as exc:
        planner.parse_action(raw, 1)
    assert exc.value.code == "duplicate_key"
    if vendor == "ollama":
        assert post.call_count == 2
        assert "Authorization" not in post.call_args.kwargs["headers"]
        payload = post.call_args.kwargs["json"]
        assert "response_format" not in payload
        wire = payload["messages"][1]["content"]
    else:
        post.assert_not_called()
        assert complete.call_args.args[0] == config.planner_provider
        assert complete.call_args.kwargs == dict(max_tokens=256, timeout_s=planner.REQUEST_TIMEOUT)
        wire = complete.call_args.args[2][1].content
        assert secret not in wire
    data = json.loads(wire)
    assert set(data) == {"memory", "hwnd_title", "ocr"}
    assert set(data["ocr"][0]) == {"text", "id"}
    assert all(value not in wire for value in ("987654", "123456", "image"))


@pytest.mark.parametrize("vendor", ["anthropic", "gemini", "ollama", "deepseek"])
def test_chat(config, monkeypatch, vendor):
    app = controller.TriAgentController(config)
    assert app.classify_target("hi") == "deepseek"
    config.chat_provider = vendor + ":test"
    assert app.classify_target("hi") == ("deepseek" if vendor == "deepseek" else "llm")
    assert app.classify_target("翻译这句话") == ("deepseek" if vendor == "deepseek" else "llm")
    assert app.classify_target("deepseek hi") == "deepseek"
    complete = AsyncMock(return_value=SimpleNamespace(provider_id=vendor, model="test", usage={}, text="ok"))
    monkeypatch.setattr(structured, "complete_text", complete)
    result = app.dispatch("llm", "hi")
    assert result.ok and result.channel == "llm-" + vendor and result.output == "ok"
    assert complete.call_args.args[0] == config.chat_provider


@pytest.mark.parametrize("vision", ["", "none", "off", "gemini:gemini-2.5-flash"])
def test_screen(config, monkeypatch, vision):
    config.vision_provider = vision
    monkeypatch.setattr(controller, "sys", SimpleNamespace(platform="win32"))
    app = controller.TriAgentController(config)
    slow = AsyncMock(return_value=controller.AgentResult("screen", True))
    monkeypatch.setattr(app, "_run_text", slow)
    provider = Mock(side_effect=RuntimeError("stop before capture"))
    monkeypatch.setattr("freefall.providers.get_provider", provider)
    result = app.dispatch("screen", "请描述当前屏幕上的全部内容")
    if vision.startswith("gemini"):
        assert provider.call_args.args[0] == vision
        assert result.error == "stop before capture"
    else:
        slow.assert_awaited_once()
        provider.assert_not_called()


def test_cli():
    args = cli.build_parser().parse_args(["dispatch", "llm", "hi", "--provider", "anthropic:claude-haiku-4-5",
                                          "--vision-provider", "gemini:gemini-2.5-flash"])
    assert args.provider == "anthropic:claude-haiku-4-5"
    assert args.vision_provider == "gemini:gemini-2.5-flash"


def test_resolution_priority(config, monkeypatch):
    config.api_key = lambda v: "key" if v == "gemini" else None
    assert planner.resolve_planner_spec(config) == ("gemini:gemini-3.1-flash-lite", False)
    monkeypatch.setenv("FREEFALL_SLOW_MODEL", "old")
    assert planner.resolve_planner_spec(config) == ("deepseek:old", True)
    config.planner_provider = "ollama:qwen:7b"
    assert planner.model_name(config) == "qwen:7b"
    assert planner.has_credentials(config)


def test_status_and_override(config, monkeypatch):
    config.chat_provider = "ollama:test"
    config.planner_provider = "gemini:test"
    monkeypatch.setattr(Config, "api_key_source", lambda self, v: "GEMINI_API_KEY" if v == "gemini" else None)
    monkeypatch.setattr(controller.chatgpt, "find_codex", lambda _: None)
    monkeypatch.setattr(controller, "list_visible_windows", lambda: [])
    app = controller.TriAgentController(config)
    status = app.status()
    assert status["chat"]["local"] and status["chat"]["ready"]
    assert status["planner"]["ready"] and not status["vision"]["ready"]
    assert "gemini" in status["configured_vendors"]

    async def screen(self, task, **kwargs):
        assert self.config.planner_provider == "ollama:test"
        assert kwargs["provider_spec"] == "off"
        return controller.AgentResult("screen", True)

    monkeypatch.setattr(controller.TriAgentController, "run_screen_task", screen)
    assert app.dispatch("screen", "hi", provider_spec="ollama:test", vision_provider="off").ok
    assert app.config.planner_provider == "gemini:test"
