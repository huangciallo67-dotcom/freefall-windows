"""Headless CI tests for v3.3.0 Phase 4 GUI dialogs, thread-safe GUI bridge, docs, and packaging."""
from __future__ import annotations

import ast
import asyncio
import json
import queue
import re
import threading
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

from freefall import win_app, win_dialogs
from freefall.config import Config, load_config, save_user_config
from freefall.guide_overlay import GuideAnnotation
from freefall.mcp import windows_backend as win_mcp
from freefall.providers import presets
from freefall.safety.killswitch import KillSwitch
from freefall.secrets import MemorySecretStore

ROOT = Path(__file__).resolve().parents[1]


def test_presets_2026_and_dual_env_keys(monkeypatch):
    zhipu = presets.resolve_preset("zhipu")
    minimax = presets.resolve_preset("minimax")
    custom = presets.resolve_preset("custom")
    assert zhipu is not None and zhipu.env_var == "ZHIPUAI_API_KEY"
    assert minimax is not None and minimax.default_base_url == "https://api.minimax.cn/v1"
    assert minimax.supports_images is True
    assert custom is not None

    cfg = Config()
    for name in ("ZHIPUAI_API_KEY", "ZHIPU_API_KEY", "OPENAI_COMPATIBLE_API_KEY", "FREEFALL_CUSTOM_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("ZHIPU_API_KEY", "legacy-zhipu-secret")
    assert cfg.api_key("zhipu") == "legacy-zhipu-secret"
    monkeypatch.setenv("ZHIPUAI_API_KEY", "official-zhipu-secret")
    assert cfg.api_key("zhipu") == "official-zhipu-secret"

    monkeypatch.setenv("FREEFALL_CUSTOM_API_KEY", "custom-fallback-secret")
    assert cfg.api_key("custom") == "custom-fallback-secret"
    assert cfg.api_key("openai-compatible") == "custom-fallback-secret"


def test_dialog_ping_status_and_role_update(tmp_path):
    msg, color = win_dialogs.format_ping_status(True, 184.6, "openai:gpt-5.4-mini ok")
    assert msg == "模型已响应，用时 185 毫秒" and color == win_dialogs.OK

    assert win_dialogs.format_ping_status(False, 10, "HTTP 401 unauthorized") == (
        "密钥未通过，请检查后重试", win_dialogs.ERR
    )
    assert win_dialogs.format_ping_status(False, 10, "invalid_api_key") == (
        "密钥未通过，请检查后重试", win_dialogs.ERR
    )
    assert win_dialogs.format_ping_status(False, 10, "HTTP 404 model_not_found") == (
        "未找到接口或模型，请核对", win_dialogs.ERR
    )
    assert win_dialogs.format_ping_status(False, 8000, "ReadTimeout: timed out") == (
        "等待超时，请检查服务后重试", win_dialogs.WARN
    )

    update = win_dialogs.build_role_update(
        {
            "planner_provider": "qwen:qwen-flash",
            "vision_provider": "",
            "chat_provider": "gemini:",
        },
        {"custom": "http://127.0.0.1:9000/v1"},
        mcp_default_mode="guide",
    )
    assert update["planner_provider"] == "dashscope:qwen-flash"
    assert update["vision_provider"] == ""
    assert update["chat_provider"] == "gemini:gemini-3.1-flash-lite"
    assert update["base_urls"] == {"custom": "http://127.0.0.1:9000/v1"}
    assert update["mcp_default_mode"] == "guide"

    cfg_path = tmp_path / "config.toml"
    save_user_config(update, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded.planner_provider == "dashscope:qwen-flash"
    assert loaded.vision_provider == ""
    assert loaded.chat_provider == "gemini:gemini-3.1-flash-lite"
    assert loaded.mcp_default_mode == "guide"

    with pytest.raises(ValueError, match="未知服务商"):
        win_dialogs.build_role_update({"planner_provider": "nonexistent:x"})
    with pytest.raises(ValueError, match="cleartext http://"):
        win_dialogs.build_role_update({}, {"openai": "http://example.com/v1"})


def test_dialog_secret_store_roundtrip():
    store = MemorySecretStore()
    ok, msg = win_dialogs.save_or_delete_vendor_key("openai", "sk-test-123456", store=store)
    assert ok and "加密保存" in msg and "sk-test-123456" not in msg
    assert store.get("OPENAI_API_KEY") == "sk-test-123456"

    ok_nl, _ = win_dialogs.save_or_delete_vendor_key("openai", "bad\nkey", store=store)
    assert not ok_nl

    ok_del, msg_del = win_dialogs.save_or_delete_vendor_key("openai", delete=True, store=store)
    assert ok_del and "清除" in msg_del
    assert store.get("OPENAI_API_KEY") is None


def test_win_app_targets_and_thread_safe_gui_bridge(tmp_path, monkeypatch):
    # Target tabs must be model-agnostic (no hardcoded Codex exclusivity) and include `llm`.
    keys = [k for k, _ in win_app.TARGET_OPTIONS]
    labels = [lbl for _, lbl in win_app.TARGET_OPTIONS]
    assert keys == ["screen", "auto", "llm", "codex", "antigravity"]
    assert not any("语音控屏(Codex)" in lbl for lbl in labels)

    # Construct headless app shell without Tk mainloop.
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    app.cfg = Config()
    app.controller = Mock()
    app.ui_queue = queue.Queue()
    app.killswitch = KillSwitch()
    app._bridge_killswitch = None
    app._bridge_lock = threading.Lock()
    app._guide_generation = 7
    app._mcp_mode = "dry-run"
    app._mcp_bridge = None
    app._append_log = Mock()

    bridge_file = tmp_path / "mcp-bridge.json"
    assert app._start_gui_bridge(path=bridge_file) is True
    assert bridge_file.is_file()
    try:
        # 1. guide_highlight must enqueue GuideAnnotation on ui_queue without touching Tk widgets.
        res = asyncio.run(
            win_mcp.call_gui_bridge(
                "guide_highlight",
                {"label": "点击此电脑", "x": 10, "y": 20, "w": 100, "h": 40, "duration_s": 3.5},
                path=bridge_file,
            )
        )
        assert res is not None and res["ok"] and res["shown_via_gui"] and not res["acted"]
        queued = [app.ui_queue.get_nowait() for _ in range(app.ui_queue.qsize())]
        guide_events = [item for item in queued if item[0] == "guide_show"]
        assert len(guide_events) == 1
        assert guide_events[0][1] == GuideAnnotation(bbox=(10, 20, 110, 60), hint="点击此电脑", duration_s=3.5)
        assert guide_events[0][2] == 7

        # 2. Invalid bounds (NaN / Inf / bool / negative) rejected cleanly.
        bad = asyncio.run(
            win_mcp.call_gui_bridge(
                "guide_highlight",
                {"label": "bad", "x": True, "y": 0, "w": 10, "h": 10},
                path=bridge_file,
            )
        )
        assert bad is not None and not bad["ok"]

        # 3. dry-run click_text through GUI bridge must NEVER invoke WindowsBackend or recurse into bridge.
        monkeypatch.setattr(win_mcp, "WindowsBackend", Mock(side_effect=AssertionError("no physical click")))
        icon = win_mcp.desktop_uia.DesktopIcon("此电脑", (8, 12, 112, 112))
        monkeypatch.setattr(win_mcp.desktop_uia, "list_desktop_icons", lambda **kw: [icon])
        monkeypatch.setattr(win_mcp.desktop_uia, "is_desktop_point_visible", lambda *xy: True)

        dry = asyncio.run(
            win_mcp.call_gui_bridge("click_text", {"text": "此电脑"}, path=bridge_file)
        )
        assert dry is not None and dry["ok"] and not dry["acted"] and dry["preview"]

        # 4. guide mode click_text through GUI bridge enqueues GuideAnnotation and NEVER clicks.
        app._mcp_mode = "guide"
        guided = asyncio.run(
            win_mcp.call_gui_bridge("click_text", {"text": "此电脑"}, path=bridge_file)
        )
        assert guided is not None and guided["ok"] and not guided["acted"] and guided["shown_via_gui"]

        # 5. stop through GUI bridge triggers killswitch, cancels controller session, and enqueues voice_escape.
        stopped = asyncio.run(win_mcp.call_gui_bridge("stop", {}, path=bridge_file))
        assert stopped is not None and stopped["stopped"]
        assert app.killswitch.stopped
        app.controller.cancel_session.assert_called_once()
        events = [app.ui_queue.get_nowait() for _ in range(app.ui_queue.qsize())]
        assert any(item[0] == "voice_escape" for item in events)
    finally:
        app._stop_gui_bridge()

    # Endpoint file must be cleaned up on bridge stop / close.
    assert not bridge_file.exists()


def test_packaging_spec_mcp_hiddenimports_and_docs():
    spec = (ROOT / "packaging" / "freefall.spec").read_text(encoding="utf-8")
    ast.parse(spec)
    for mod in (
        "mcp", "mcp.server.fastmcp", "starlette", "sse_starlette",
        "uvicorn", "pydantic", "pydantic_settings", "typing_extensions",
        "httpx", "httpx_sse", "certifi", "sniffio",
        "anyio", "jsonschema", "model.int8.onnx", "sense-voice",
    ):
        assert mod in spec

    doc = (ROOT / "docs" / "mcp-clients.md").read_text(encoding="utf-8")
    for client in (
        "Claude Desktop", "Claude Code", "Cursor", "Windsurf",
        "Antigravity", "Codex CLI", "VS Code", "Cherry Studio",
    ):
        assert client in doc

    # Verify every JSON and TOML code block in docs/mcp-clients.md parses cleanly.
    json_blocks = re.findall(r"```json\s*(.*?)\s*```", doc, flags=re.S)
    toml_blocks = re.findall(r"```toml\s*(.*?)\s*```", doc, flags=re.S)
    assert len(json_blocks) >= 8 and len(toml_blocks) >= 2
    for block in json_blocks:
        json.loads(block)
    for block in toml_blocks:
        tomllib.loads(block)
