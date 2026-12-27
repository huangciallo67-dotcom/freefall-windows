"""Windows screen routing with fake UIA, OCR engines, display, focus and input."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from PIL import Image

from freefall import _win32, config, instant
from freefall.agents import controller
from freefall.capture import desktop_uia, ocr_win as ocr, uia_tier0 as uia
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry


HWND = 42
WINDOW = _win32.ForegroundWindowInfo(43, HWND, "Edit", "App", os.getpid() + 1, "App", False, None)
TARGET = uia.ControlCandidate((1,), "save", "Save", "Button", uia.Rect(-80, 10, -40, 30), True, False)
UPDATED = replace(TARGET, rect=uia.Rect(-70, 20, -30, 40))
OCR_POINT = (220, 160)


def snapshot(*candidates, status="ok", truncated=False, hwnd=HWND):
    return uia.SnapshotResult(status, hwnd, candidates, len(candidates), truncated, 1.0)


@pytest.fixture
def screen(monkeypatch):
    for module in (controller, instant, ocr):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    for key in ("CLICK_MOVE", "CLICK_HOLD", "CLICK_POST", "MULTI_STEP_GAP"):
        monkeypatch.setenv(f"FREEFALL_{key}_MS", "0")
    monkeypatch.delenv("FREEFALL_UIA_TIER0", raising=False)
    monkeypatch.delenv("FREEFALL_UIA_TIER0_ENABLED", raising=False)
    provider = Mock(spec=uia.Tier0Provider)
    provider.snapshot.return_value = snapshot(TARGET)
    provider.revalidate.return_value = uia.RevalidateResult("ok", UPDATED)
    factory = Mock(return_value=provider)
    monkeypatch.setattr(uia, "Tier0Provider", factory)
    monkeypatch.setattr(desktop_uia, "find_desktop_icon", Mock(return_value=None))
    monkeypatch.setattr(_win32, "inspect_foreground_window", Mock(return_value=WINDOW))
    monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: None)
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: None)
    monkeypatch.setattr(_win32, "inspect_window_at", Mock(return_value={"hwnd": HWND}))
    monkeypatch.setattr(_win32, "focus_window_at", Mock(return_value=HWND))
    monkeypatch.setattr(_win32, "get_double_click_interval_ms", lambda: 5)
    display = DisplayGeometry(1, -100, 0, 600, 400, 1.5, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda idx: display)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (600, 400))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer: capture)
    monkeypatch.setattr(ocr, "_prefetched", None)
    monkeypatch.setattr(ocr, "take_prefetched_match", Mock(wraps=ocr.take_prefetched_match))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    winrt = Mock(return_value=[ocr.OCRBox("Save", (300, 150, 340, 170))])
    rapid = Mock(return_value=[])
    monkeypatch.setattr(ocr, "_run_winrt_pass", winrt)
    monkeypatch.setattr(ocr, "_run_rapid_pass", rapid)
    mouse = Mock()
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live: mouse)
    app = controller.TriAgentController(config.Config())

    def run(task="点击Save", live=True, **kwargs):
        return app.dispatch("screen", task, live=live, **kwargs)

    def presses():
        return [(e.x, e.y, e.button) for (e,), _ in mouse.post.call_args_list if e.kind == "mouse_down"]

    return SimpleNamespace(app=app, run=run, provider=provider, factory=factory, capture=capture,
                           mouse=mouse, winrt=winrt, rapid=rapid, presses=presses)


def assert_no_ocr(screen):
    ocr.take_prefetched_match.assert_not_called()
    screen.capture.grab.assert_not_called()
    screen.winrt.assert_not_called()
    screen.rapid.assert_not_called()


def assert_ocr_click(screen, result):
    assert result.ok and result.meta["tier"] == "winrt_full"
    screen.winrt.assert_called_once()
    screen.rapid.assert_not_called()
    assert screen.presses() == [(*OCR_POINT, "left")]


@pytest.mark.parametrize("verb,button,count", [("点击", "left", 1), ("双击", "left", 2), ("右击", "right", 1)])
def test_uses_revalidated_physical_center(screen, verb, button, count):
    screen.factory.assert_not_called()
    result = screen.run(verb + "ＳＡＶＥ")
    assert result.ok and result.meta["tier"] == "uia_tier0" and not result.meta["ocr"]
    assert (result.meta["x"], result.meta["y"]) == UPDATED.rect.center
    assert screen.provider.method_calls == [
        call.snapshot(HWND), call.revalidate(TARGET, hwnd=HWND, budget_ms=150),
    ]
    _win32.focus_window_at.assert_called_once_with(*UPDATED.rect.center)
    assert screen.presses() == [(*UPDATED.rect.center, button)] * count
    assert_no_ocr(screen)


@pytest.mark.parametrize("source", ["config", "env", "env_with_existing_controller"])
def test_disabled_never_constructs_provider(screen, monkeypatch, tmp_path, source):
    if source == "config":
        screen.app.config = config.Config(uia_tier0_enabled=False)
    else:
        monkeypatch.setenv("FREEFALL_UIA_TIER0", "0")
        if source == "env":
            path = tmp_path / "settings.toml"
            path.write_text("uia_tier0_enabled = true", encoding="utf-8")
            screen.app.config = config.load_config(path)
            assert screen.app.config.uia_tier0_enabled is False
    assert_ocr_click(screen, screen.run())
    screen.factory.assert_not_called()
    assert not screen.provider.method_calls


def test_disabled_also_skips_desktop_uia(screen):
    _win32.inspect_foreground_window.return_value = replace(
        WINDOW, root_class_name="Progman", blocked_reason="protected_shell",
    )
    screen.app.config.uia_tier0_enabled = False
    assert_ocr_click(screen, screen.run())
    screen.factory.assert_not_called()
    desktop_uia.find_desktop_icon.assert_not_called()


def test_config_strict_boolean_and_trust_boundary(screen, tmp_path, monkeypatch):
    assert config.Config().uia_tier0_enabled is True
    with pytest.raises(ValueError, match="uia_tier0_enabled"):
        config.Config(uia_tier0_enabled=1)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    config.CWD_CONFIG.write_text('uia_tier0_enabled = "false"', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="uia_tier0_enabled"):
        config.load_config(config.CWD_CONFIG)
    config.CWD_CONFIG.write_text("uia-tier0-enabled = false", encoding="utf-8")
    assert config.load_config().uia_tier0_enabled is True
    assert config.load_config(config.CWD_CONFIG).uia_tier0_enabled is False
    monkeypatch.setenv("FREEFALL_UIA_TIER0", "1")
    assert config.load_config(config.CWD_CONFIG).uia_tier0_enabled is True


@pytest.mark.parametrize("status", ["empty_tree", "timeout", "circuit_open", "unavailable", "error"])
@pytest.mark.parametrize("stage", ["snapshot", "revalidate"])
def test_unavailable_falls_through_once(screen, status, stage):
    if stage == "snapshot":
        screen.provider.snapshot.return_value = snapshot(status=status)
    else:
        screen.provider.revalidate.return_value = uia.RevalidateResult(status)
    assert_ocr_click(screen, screen.run())
    assert screen.provider.snapshot.call_count == 1
    assert screen.provider.revalidate.call_count == (stage == "revalidate")


def test_exception_then_winrt_miss_reaches_rapidocr(screen):
    order = Mock()
    order.attach_mock(screen.provider.snapshot, "snapshot")
    order.attach_mock(screen.winrt, "winrt")
    order.attach_mock(screen.rapid, "rapid")
    screen.provider.snapshot.side_effect = RuntimeError("provider unavailable")
    screen.winrt.return_value = []
    screen.rapid.return_value = [ocr.OCRBox("Save", (300, 150, 340, 170))]
    result = screen.run()
    assert result.ok and result.meta["tier"] == "rapid_fast"
    assert [item[0] for item in order.method_calls] == ["snapshot", "winrt", "rapid"]
    assert screen.presses() == [(*OCR_POINT, "left")]


@pytest.mark.parametrize("stage", ["snapshot", "revalidate", "rescan", "second_check"])
def test_integrity_denial_is_terminal_and_visible(screen, stage):
    blocked = snapshot(status="blocked_integrity")
    denied = uia.RevalidateResult("blocked_integrity")
    stale = uia.RevalidateResult("missing")
    screen.provider.snapshot.side_effect = {
        "snapshot": [blocked], "revalidate": [snapshot(TARGET)],
        "rescan": [snapshot(TARGET), blocked], "second_check": [snapshot(TARGET)] * 2,
    }[stage]
    screen.provider.revalidate.side_effect = [stale, denied] if stage in {"rescan", "second_check"} else [denied]
    logs = []
    result = screen.run(on_log=logs.append)
    assert not result.ok and "UIPI" in result.error
    assert result.meta["status"] == "blocked_integrity" and result.meta["uipi_blocked"]
    assert any("uipi_blocked" in line for line in logs)
    assert_no_ocr(screen)
    _win32.focus_window_at.assert_not_called()
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("status", ["drifted", "missing", "renamed", "disabled"])
@pytest.mark.parametrize("recovers", [False, True])
def test_one_rescan_then_only_fresh_checked_or_ocr_coordinates(screen, status, recovers):
    fresh = replace(TARGET, runtime_id=(2,), rect=uia.Rect(50, 40, 90, 60))
    checked = replace(fresh, rect=uia.Rect(60, 50, 100, 70))
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(fresh)]
    screen.provider.revalidate.side_effect = [
        uia.RevalidateResult(status, TARGET), uia.RevalidateResult("ok" if recovers else status, checked),
    ]
    result = screen.run()
    assert screen.provider.method_calls == [
        call.snapshot(HWND), call.revalidate(TARGET, hwnd=HWND, budget_ms=150),
        call.snapshot(HWND), call.revalidate(fresh, hwnd=HWND, budget_ms=150),
    ]
    if recovers:
        assert result.ok and screen.presses() == [(*checked.rect.center, "left")]
        assert_no_ocr(screen)
    else:
        assert_ocr_click(screen, result)


def test_stale_revalidation_discards_older_ocr_prefetch_even_if_rescan_is_empty(screen, monkeypatch):
    from freefall.capture.displays import pick_display

    rect = (-100, 0, 500, 400)
    monkeypatch.setattr(ocr, "_foreground", lambda: (HWND, rect))
    # The prefetched box maps to TARGET's old physical center on the display at x=-100.
    old = ocr.OCRBox("Save", (20, 10, 60, 30), tier="winrt_full")
    ocr._prefetched = ocr._Prefetch(HWND, time.monotonic(), 5, pick_display(0), rect, (600, 400),
                                    (0, 0, 600, 400), (old,))
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(status="empty_tree")]
    screen.provider.revalidate.return_value = uia.RevalidateResult("drifted")
    assert_ocr_click(screen, screen.run())
    assert screen.provider.snapshot.call_count == 2
    screen.provider.revalidate.assert_called_once()


@pytest.mark.parametrize("snap", [
    snapshot(TARGET, replace(UPDATED, name="  ＳＡＶＥ  ", runtime_id=(2,))),
    snapshot(TARGET, truncated=True),
    snapshot(TARGET, hwnd=HWND + 1),
    snapshot(replace(TARGET, name="Save as")),
    snapshot(replace(TARGET, is_password=True)),
    snapshot(replace(TARGET, name="[PASSWORD]")),
    snapshot(replace(TARGET, is_enabled=False)),
    snapshot(replace(TARGET, is_offscreen=True)),
    snapshot(replace(TARGET, rect=uia.Rect(3, 5, 3, 9))),
], ids=["duplicate", "partial", "wrong-window", "substring", "password", "masked", "disabled",
        "offscreen", "invalid-rect"])
def test_no_unique_safe_exact_candidate(screen, snap):
    screen.provider.snapshot.return_value = snap
    assert_ocr_click(screen, screen.run())
    screen.provider.revalidate.assert_not_called()


@pytest.mark.parametrize("candidate", [
    None, replace(UPDATED, is_password=True), replace(UPDATED, name="[PASSWORD]"),
    replace(UPDATED, is_enabled=False), replace(UPDATED, is_offscreen=True), replace(UPDATED, name="Send"),
])
def test_ok_requires_a_safe_revalidated_candidate(screen, candidate):
    screen.provider.revalidate.return_value = uia.RevalidateResult("ok", candidate)
    assert_ocr_click(screen, screen.run())
    screen.provider.snapshot.assert_called_once()


def test_revalidated_center_moved_into_exclusion(screen):
    result = screen.run(exclude_rect=(-55, 25, -45, 35))
    screen.provider.revalidate.assert_called_once()
    assert_ocr_click(screen, result)


def test_password_placeholder_is_never_a_click_label(screen):
    screen.provider.snapshot.return_value = snapshot(replace(TARGET, is_password=True))
    result = screen.run("点击[PASSWORD]")
    assert not result.ok and result.meta["blocked"]
    screen.provider.revalidate.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_no_ocr(screen)


@pytest.mark.parametrize("task", ["点击删除", "点击支 付", "点击D盘"])
def test_sensitive_labels_and_drive_do_not_enter_uia(screen, monkeypatch, task):
    monkeypatch.setattr(ocr, "search_text", Mock(return_value=ocr.OCRResult("ambiguous")))
    assert not screen.run(task).ok
    screen.factory.assert_not_called()
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("task,options", [
    ("点击Save", {"live": False}), ("点击Save", {"guide": True}), ("指给我看Save", {}),
    ("找Save", {}), ("关闭标签页", {}), ("打开D盘", {}), ("打开Save", {}), ("点击", {}),
])
def test_non_click_routes_never_construct_provider(screen, monkeypatch, task, options):
    monkeypatch.setattr(controller, "_open_drive", Mock(return_value=(True, "drive")))
    monkeypatch.setattr(controller, "open_windows_target", Mock(return_value=(True, "shortcut")))
    action = _win32.WindowActionResult(True, "close_tab", False, False, HWND, "App", "done")
    monkeypatch.setattr(_win32, "execute_window_action", Mock(return_value=action))
    result = screen.run(task, **options)
    assert result.ok or result.meta.get("incomplete")
    screen.factory.assert_not_called()
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("info", [
    replace(WINDOW, blocked_reason="self_process", pid=os.getpid()),
    replace(WINDOW, root_class_name="ConsoleWindowClass"),
    replace(WINDOW, blocked_reason="overlay"),
    replace(WINDOW, hwnd=0, root_hwnd=0, blocked_reason="no_foreground_window"),
])
def test_unsafe_foregrounds_bypass_provider(screen, monkeypatch, info):
    _win32.inspect_foreground_window.return_value = info
    monkeypatch.setattr(ocr, "search_text", Mock(return_value=ocr.OCRResult("ambiguous")))
    assert not screen.run().ok
    screen.factory.assert_not_called()
    screen.mouse.post.assert_not_called()


def test_known_uipi_denial_stops_before_localization(screen):
    _win32.inspect_foreground_window.return_value = replace(WINDOW, uipi_blocked=True)
    result = screen.run()
    assert not result.ok and result.meta["uipi_blocked"] and "UIPI" in result.error
    screen.factory.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_no_ocr(screen)


@pytest.mark.parametrize("point,reason", [
    ({"hwnd": HWND, "uipi_blocked": True}, "uipi_blocked"),
    ({"hwnd": HWND + 1}, "occluded"),
    ({"hwnd": HWND, "overlay": True}, "occluded"),
])
def test_input_guard_rechecks_window_at_revalidated_center(screen, point, reason):
    _win32.inspect_window_at.return_value = point
    result = screen.run()
    assert not result.ok and result.meta["reason"] == reason
    _win32.inspect_window_at.assert_called_once_with(*UPDATED.rect.center)
    _win32.focus_window_at.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_no_ocr(screen)


def test_foreground_switch_during_revalidation_cancels_both_routes(screen):
    def switched(*args, **kwargs):
        _win32.inspect_foreground_window.return_value = replace(WINDOW, hwnd=87, root_hwnd=87)
        return uia.RevalidateResult("ok", UPDATED)

    screen.provider.revalidate.side_effect = switched
    result = screen.run()
    assert not result.ok and result.meta["reason"] == "window_changed"
    _win32.focus_window_at.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_no_ocr(screen)


def test_session_cancelled_during_revalidation_discards_late_hit(screen):
    def cancelled(*args, **kwargs):
        screen.app.cancel_session()
        return uia.RevalidateResult("ok", UPDATED)

    screen.provider.revalidate.side_effect = cancelled
    result = screen.run()
    assert not result.ok and result.meta["reason"] == "session_cancelled"
    screen.provider.close.assert_called_once()
    screen.mouse.post.assert_not_called()
    assert_no_ocr(screen)


@pytest.mark.parametrize("stage", ["snapshot", "revalidate"])
def test_esc_twice_interrupts_native_wait_without_falling_through(screen, stage):
    switch = KillSwitch()
    started, release = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        started.set()
        release.wait(3)
        return getattr(screen.provider, stage).return_value

    getattr(screen.provider, stage).side_effect = slow

    async def run():
        pending = asyncio.create_task(screen.app.run_screen_task("点击Save", live=True, killswitch=switch))
        try:
            async with asyncio.timeout(2):
                while not started.is_set():
                    await asyncio.sleep(0.005)
            assert not switch.on_escape(1.0)
            assert switch.on_escape(1.1)
            return await asyncio.wait_for(pending, 0.5)
        finally:
            release.set()

    result = asyncio.run(run())
    assert not result.ok and result.meta["reason"] == "emergency_stop"
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


def test_each_chain_step_gets_its_own_lookup_and_revalidation(screen):
    second = replace(TARGET, name="Next", runtime_id=(2,), rect=uia.Rect(60, 80, 90, 100))
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(second)]
    screen.provider.revalidate.side_effect = [
        uia.RevalidateResult("ok", UPDATED), uia.RevalidateResult("ok", second),
    ]
    result = screen.run("点击Save，然后右击Next", provider_spec="fake:test")
    assert result.ok and result.meta["steps"] == 2
    assert screen.provider.method_calls == [
        call.snapshot(HWND), call.revalidate(TARGET, hwnd=HWND, budget_ms=150),
        call.snapshot(HWND), call.revalidate(second, hwnd=HWND, budget_ms=150),
    ]
    assert screen.presses() == [(*UPDATED.rect.center, "left"), (*second.rect.center, "right")]
    assert_no_ocr(screen)
    screen.factory.assert_called_once()
    screen.app.cancel_session()
    screen.app.cancel_session()
    screen.provider.close.assert_called_once()
