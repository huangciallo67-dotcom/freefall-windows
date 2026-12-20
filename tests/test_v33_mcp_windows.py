import asyncio
import json
import socket
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from freefall.config import Config
from freefall.mcp import build, windows_backend as win
from freefall.server import Session


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEFALL_MCP_MODE", raising=False)
    monkeypatch.setattr(win, "WindowsBackend", Mock(side_effect=AssertionError("physical input")))
    return win.WindowsMcpBackend(Config(), allow_live=False, bridge_path=tmp_path/"bridge.json",
                                 audit_path=tmp_path/"audit.jsonl", controller=Mock())


def test_sdk(backend):
    async def run():
        assert backend.mode == "dry-run"
        async with create_connected_server_and_client_session(build(Session(Config()))) as client:
            assert len((await client.list_tools()).tools) == 9
        async with create_connected_server_and_client_session(build(backend)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert len(names) == 16
            assert {"freefall_" + op for op in ("observe_ocr", "list_desktop_icons", "guide_highlight",
                    "click_text", "open_target", "window_action", "click_anywhere")} <= names
            for mode in ("live", "drive"):
                result = await client.call_tool("freefall_set_mode", {"mode": mode})
                assert result.isError and "explicit local user consent" in result.content[0].text
                assert (await client.call_tool("freefall_run_task", {"text": "go", "mode": mode})).isError
                assert backend.mode == "dry-run"
            for target in ("cmd /c del foo", "calc & whoami", "powershell -enc ..."):
                result = await client.call_tool("freefall_open_target", {"target": target})
                assert json.loads(result.content[0].text)["blocked"]
    asyncio.run(run())


def test_guide(backend, monkeypatch):
    icon = win.desktop_uia.DesktopIcon("图标", (10, 20, 40, 60))
    monkeypatch.setattr(win.desktop_uia, "list_desktop_icons", lambda **kw: [icon])
    monkeypatch.setattr(win.desktop_uia, "is_desktop_point_visible", lambda *xy: True)
    calls = []

    def handler(op, args):
        calls.append(op)
        return {"shown_via_gui": True}

    with win.GuiBridgeServer(handler, backend.bridge_path):
        assert asyncio.run(backend.call("click_text", text="图标"))["preview"]
        backend.set_mode("guide")
        result = asyncio.run(backend.call("click_text", text="图标"))
        assert not result["acted"] and result["shown_via_gui"]
        assert asyncio.run(backend.call("guide_highlight", label="x", target_text="图标"))["bbox"] == icon.bbox
        with pytest.raises(ValueError, match="guide_mode"):
            asyncio.run(backend.call("act", lines=["click 1 2"]))
        assert calls == ["guide_highlight"] * 2
    win.WindowsBackend.assert_not_called()


@pytest.mark.parametrize("reason", ["hook", "uipi_blocked", "ConsoleWindowClass",
                                     "CASCADIA_HOSTING_WINDOW_CLASS", "mintty"])
def test_live_denials(backend, monkeypatch, reason):
    backend.allow_live = True
    backend.set_mode("live")
    monitor = Mock()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(backend.kernel, "start_live_monitor",
                        lambda switch: (None, "failed") if reason == "hook" else (monitor, None))
    monkeypatch.setattr(win._win32, "inspect_foreground_window", lambda: dict(hwnd=1, class_name=reason))
    monkeypatch.setattr(win._win32, "inspect_window_at", lambda *xy: dict(hwnd=1, uipi_blocked=True))
    monkeypatch.setattr(backend, "_locate", lambda *args: ("X", (1, 1, 5, 5), 1))
    result = asyncio.run(backend.call("click_text", text="X"))
    assert result["blocked"]
    assert result["reason"] == {"hook": "killswitch_hook_unavailable",
                                "uipi_blocked": reason}.get(reason, "console_window")
    if reason != "hook":
        monitor.stop.assert_called_once()
    win.WindowsBackend.assert_not_called()


def test_bridge(tmp_path):
    path = tmp_path/"endpoint.json"
    handler = Mock(return_value={"ok": True})
    with win.GuiBridgeServer(handler, path) as server:
        assert server._server.server_address == ("127.0.0.1", server.port)
        assert win.discover_gui_bridge(path)[:2] == (server.port, server.token)
        for extra in ({}, {"token": "x"*40}):
            with socket.create_connection(("127.0.0.1", server.port), timeout=2) as sock:
                sock.sendall(json.dumps(dict(op="test", args={}, **extra)).encode() + b"\n")
                assert json.loads(sock.makefile("rb").readline())["error"] == "unauthorized"
        handler.assert_not_called()
        assert asyncio.run(win.call_gui_bridge("foo", {"x": 1}, path=path)) == {"ok": True}
        handler.assert_called_once_with("foo", {"x": 1})
        old = path.read_bytes()
    assert not path.exists()
    path.write_bytes(old)
    assert asyncio.run(win.call_gui_bridge("foo", {}, path=path)) is None
    for invalid in ({"pid": True}, {"port": 65536}, {"token": "a "*32}, {"token": "短"*40}):
        path.write_text(json.dumps({**json.loads(old), **invalid}), encoding="utf-8")
        assert win.discover_gui_bridge(path) is None


def test_audit(backend, monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", "sensitive-test-value")
    args = {"nested": [{"token": "hidden", "jpeg": "pixels", "text": "中文 sensitive-test-value"}],
            "long": "长"*300, "bad_float": float("nan"), "inf_float": float("inf")}
    backend.audit.log("test", "guide", True, "ok", 1, args)
    raw = backend.audit.path.read_text(encoding="utf-8")
    assert "中文" in raw and all(s not in raw for s in ("hidden", "pixels", "sensitive-test-value"))
    row = json.loads(raw)
    assert len(row["args"]["long"]) == 200
    assert row["args"]["bad_float"] == "nan" and row["args"]["inf_float"] == "inf"
    win.McpAuditLogger(backend.audit.path.parent).log("test", "guide", True, "ok", 1, args)

    with pytest.raises(ValueError, match="explicit local user consent"):
        asyncio.run(backend.call("set_mode", mode="live"))
    lines = backend.audit.path.read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(lines[-1])["status"] == "denied:live_requires_consent"


def test_guide_point_blocked_and_bridge_preserves_long_filenames(backend):
    backend.set_mode("guide")
    with pytest.raises(ValueError, match="guide_mode"):
        asyncio.run(backend._screen_point("click ok"))

    long_name = "FreefallWindows-Setup-3.3.0-x64.exe"
    with win.GuiBridgeServer(lambda op, args: {
        "count": 1,
        "icons": [{"name": long_name, "bbox": [1, 2, 3, 4], "center": [2, 3], "visible": True}],
    }, backend.bridge_path):
        got = asyncio.run(backend.call("list_desktop_icons"))
    assert got["icons"][0]["name"] == long_name


def test_task_and_stop(backend):
    backend.controller.run_screen_task = AsyncMock(return_value={"ok": True})

    async def run():
        task = await backend.call("run_task", text="test")
        await backend._job
        assert (await backend.call("task_status", id=task["task_id"]))["status"] == "done"
        assert not backend.controller.run_screen_task.call_args.kwargs["live"]
        assert (await backend.call("stop"))["stopped"]
        assert (await backend.call("click_text", text="x"))["reason"] == "emergency_stop"
    asyncio.run(run())


def test_mode_sources(monkeypatch):
    config = Config(mcp_default_mode="guide")
    monkeypatch.delenv("FREEFALL_MCP_MODE", raising=False)
    assert win.WindowsMcpBackend(config).mode == "guide"
    monkeypatch.setenv("FREEFALL_MCP_MODE", "live")
    assert win.WindowsMcpBackend(config).mode == "live"
    assert win.WindowsMcpBackend(config, mode="guide").mode == "guide"
    assert win.WindowsMcpBackend(config, allow_live=False).mode == "dry-run"
    backend = win.WindowsMcpBackend(config, mode="drive")
    assert backend.mode == "dry-run"
    with pytest.raises(ValueError, match="explicit local user consent"):
        backend.set_mode("drive")


def test_ocr_and_icons(backend, monkeypatch):
    secret = "secret-credential"
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", secret)
    monkeypatch.setattr(win.text_planner, "foreground", lambda **kw: (42, secret, (0, 0, 100, 100), "Editor"))
    monkeypatch.setattr(win.ocr_win, "observe_window_boxes",
                        lambda *args, **kw: [win.ocr_win.OCRBox(secret, (1, 2, 10, 20))])
    view = asyncio.run(backend.call("observe_ocr", hwnd=42))
    assert secret not in json.dumps(view) and "jpeg" not in view
    assert view["boxes"][0]["w"] == 9
    icon = win.desktop_uia.DesktopIcon("Ａ pp", (1, 2, 5, 6))
    monkeypatch.setattr(win.desktop_uia, "list_desktop_icons", lambda **kw: [icon])
    monkeypatch.setattr(win.desktop_uia, "is_desktop_point_visible", lambda *xy: False)
    result = asyncio.run(backend.call("list_desktop_icons", query="app"))
    assert result["count"] == 1 and not result["icons"][0]["visible"]


def test_mock_live_click(backend, monkeypatch):
    backend.allow_live = True
    backend.set_mode("drive")
    monitor, device, invalidate = Mock(), Mock(), Mock()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(backend.kernel, "start_live_monitor", lambda switch: (monitor, None))
    monkeypatch.setattr(win._win32, "inspect_foreground_window", lambda: SimpleNamespace(hwnd=1, class_name="Editor"))
    monkeypatch.setattr(win._win32, "inspect_window_at", lambda *xy: dict(hwnd=1, class_name="Editor"))
    monkeypatch.setattr(win._win32, "decide_click_count_at", lambda *a, **kw: SimpleNamespace(click_count=1))
    monkeypatch.setattr(backend, "_locate", lambda *a: ("X", (1, 1, 5, 5), 1))
    monkeypatch.setattr(win, "WindowsBackend", lambda: device)
    monkeypatch.setattr(win.ocr_win, "invalidate_cache", invalidate)
    monkeypatch.setattr(win.ocr_win, "clear_ocr_cache", Mock())
    result = asyncio.run(backend.call("click_text", text="X"))
    assert result["acted"]
    assert [c.args[0].kind for c in device.post.call_args_list] == ["mouse_move", "mouse_down", "mouse_up"]
    monitor.stop.assert_called_once()
    invalidate.assert_called_once_with(reason="post_click")
