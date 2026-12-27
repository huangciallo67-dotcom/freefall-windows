"""Windows screen routing with fake UIA, OCR engines, display, focus and input."""
from __future__ import annotations

import asyncio
import gc
import os
import threading
import time
import weakref
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call

import pytest
from PIL import Image

from freefall import _win32, config, instant
from freefall.agents import controller
from freefall.capture import desktop_uia, ocr_win as ocr, uia_tier0 as uia
from freefall.capture.uia_tier0 import Tier0Provider
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry


HWND = 42
WINDOW = _win32.ForegroundWindowInfo(43, HWND, "Edit", "App", os.getpid() + 1, "App", False, None)
TARGET = uia.ControlCandidate((1,), "save", "Save", "Button", uia.Rect(-80, 10, -40, 30), True, False, hwnd=HWND)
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
    provider.generation = 7
    provider.snapshot.return_value = snapshot(TARGET)
    provider.revalidate.return_value = uia.RevalidateResult("ok", UPDATED)
    provider.verify_point.return_value = uia.RevalidateResult("ok", UPDATED)
    factory = Mock(return_value=provider)
    monkeypatch.setattr(uia, "Tier0Provider", factory)
    monkeypatch.setattr(desktop_uia, "find_desktop_icon", Mock(return_value=None))
    monkeypatch.setattr(_win32, "inspect_foreground_window", Mock(return_value=WINDOW))
    monkeypatch.setattr(_win32, "_check_pid_uipi_blocked", lambda pid: False)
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
    screen.capture.grab_frame.assert_not_called()
    screen.winrt.assert_not_called()
    screen.rapid.assert_not_called()


def assert_ocr_click(screen, result):
    assert result.ok and result.meta["tier"] == "winrt_full"
    screen.winrt.assert_called_once()
    screen.rapid.assert_not_called()
    assert screen.presses() == [(*OCR_POINT, "left")]


def lookup_calls(deadline, target, checked=None, count=1):
    common = {"generation": 7, "deadline": deadline}
    calls = [
        call.snapshot(HWND, outcome_gate=ANY, **common),
        call.revalidate(target, hwnd=HWND, budget_ms=150, **common),
    ]
    if checked:
        calls.extend([call.verify_point(checked, *checked.rect.center, hwnd=HWND, **common)] * count)
    return calls


@pytest.mark.parametrize("verb,button,count", [("点击", "left", 1), ("双击", "left", 2), ("右击", "right", 1)])
def test_uses_revalidated_physical_center(screen, verb, button, count):
    screen.factory.assert_not_called()
    result = screen.run(verb + "ＳＡＶＥ")
    assert result.ok and result.meta["tier"] == "uia_tier0" and not result.meta["ocr"]
    assert (result.meta["x"], result.meta["y"]) == UPDATED.rect.center
    deadline = screen.provider.snapshot.call_args.kwargs["deadline"]
    assert isinstance(screen.provider.snapshot.call_args.kwargs["outcome_gate"], uia.SnapshotOutcomeGate)
    assert screen.provider.method_calls == lookup_calls(deadline, TARGET, UPDATED, count)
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


@pytest.mark.parametrize("status", ["empty_tree", "timeout", "circuit_open", "unavailable", "error",
                                    "busy", "unsupported", "incomplete", "com_error", "miss"])
@pytest.mark.parametrize("stage", ["snapshot", "revalidate"])
def test_unavailable_falls_through_once(screen, status, stage):
    if stage == "snapshot":
        screen.provider.snapshot.return_value = snapshot(status=status)
    else:
        screen.provider.revalidate.return_value = uia.RevalidateResult(status)
    result = screen.run()
    if (status, stage) == ("timeout", "revalidate"):
        assert not result.ok and result.meta["blocked"] and result.meta["status"] == "timeout"
        assert_no_ocr(screen)
        screen.mouse.post.assert_not_called()
    else:
        assert_ocr_click(screen, result)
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


@pytest.mark.parametrize("status", ["drifted", "missing", "renamed", "identity_mismatch"])
@pytest.mark.parametrize("recovers", [False, True])
def test_one_rescan_then_only_fresh_checked_or_ocr_coordinates(screen, status, recovers):
    fresh = replace(TARGET, runtime_id=(2,), rect=uia.Rect(50, 40, 90, 60))
    checked = replace(fresh, rect=uia.Rect(60, 50, 100, 70))
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(fresh)]
    screen.provider.revalidate.side_effect = [
        uia.RevalidateResult(status, TARGET), uia.RevalidateResult("ok" if recovers else status, checked),
    ]
    result = screen.run()
    deadline = screen.provider.snapshot.call_args.kwargs["deadline"]
    assert screen.provider.method_calls == (
        lookup_calls(deadline, TARGET) + lookup_calls(deadline, fresh, checked if recovers else None)
    )
    first, second = (request.kwargs["outcome_gate"] for request in screen.provider.snapshot.call_args_list)
    assert isinstance(first, uia.SnapshotOutcomeGate) and isinstance(second, uia.SnapshotOutcomeGate)
    assert first is not second
    if recovers:
        assert result.ok and screen.presses() == [(*checked.rect.center, "left")]
        assert_no_ocr(screen)
    elif status in {"renamed", "identity_mismatch"}:
        assert not result.ok and result.meta["status"] == "identity_mismatch"
        assert_no_ocr(screen)
        screen.mouse.post.assert_not_called()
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
    snapshot(TARGET, truncated=True),
    snapshot(TARGET, hwnd=HWND + 1),
    snapshot(replace(TARGET, name="Save as")),
    snapshot(replace(TARGET, is_password=True)),
    snapshot(replace(TARGET, name="[PASSWORD]")),
    snapshot(replace(TARGET, is_offscreen=True)),
    snapshot(replace(TARGET, rect=SimpleNamespace(is_valid=lambda: False))),
], ids=["partial", "wrong-window", "substring", "password", "masked", "offscreen", "invalid-rect"])
def test_no_unique_safe_exact_candidate(screen, snap):
    screen.provider.snapshot.return_value = snap
    assert_ocr_click(screen, screen.run())
    screen.provider.revalidate.assert_not_called()


@pytest.mark.parametrize("candidate", [
    None, replace(UPDATED, is_password=True), replace(UPDATED, name="[PASSWORD]"),
    replace(UPDATED, is_enabled=False), replace(UPDATED, is_offscreen=True), replace(UPDATED, name="Send"),
    replace(UPDATED, runtime_id=(999,)), replace(UPDATED, hwnd=HWND + 1),
])
def test_ok_requires_a_safe_revalidated_candidate(screen, candidate):
    screen.provider.revalidate.return_value = uia.RevalidateResult("ok", candidate)
    result = screen.run()
    assert not result.ok and result.meta["status"] == "identity_mismatch"
    assert screen.provider.snapshot.call_count == screen.provider.revalidate.call_count == 2
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


def test_revalidated_center_moved_into_exclusion(screen):
    result = screen.run(exclude_rect=(-55, 25, -45, 35))
    assert screen.provider.snapshot.call_count == screen.provider.revalidate.call_count == 2
    ocr.take_prefetched_match.assert_not_called()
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
    screen.provider.cancel.assert_called_once()
    screen.provider.close.assert_not_called()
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


def test_each_chain_step_gets_its_own_lookup_and_revalidation(screen, monkeypatch):
    # Make the two entry times distinct even on a coarse Windows system clock.
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(
        monotonic=lambda: now[0], perf_counter=time.perf_counter, sleep=time.sleep,
    ))

    def post(event):
        if event.kind == "mouse_up":
            now[0] += 0.1

    screen.mouse.post.side_effect = post
    second = replace(TARGET, name="Next", runtime_id=(2,), rect=uia.Rect(60, 80, 90, 100))
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(second)]
    screen.provider.revalidate.side_effect = [
        uia.RevalidateResult("ok", UPDATED), uia.RevalidateResult("ok", second),
    ]
    result = screen.run("点击Save，然后右击Next", provider_spec="fake:test")
    assert result.ok and result.meta["steps"] == 2
    first_deadline, second_deadline = [c.kwargs["deadline"] for c in screen.provider.snapshot.call_args_list]
    assert first_deadline < second_deadline
    assert screen.provider.method_calls == (
        lookup_calls(first_deadline, TARGET, UPDATED) + lookup_calls(second_deadline, second, second)
    )
    assert screen.presses() == [(*UPDATED.rect.center, "left"), (*second.rect.center, "right")]
    assert_no_ocr(screen)
    screen.factory.assert_called_once()
    screen.app.cancel_session()
    screen.app.cancel_session()
    assert screen.provider.cancel.call_count == 2
    screen.provider.close.assert_not_called()
    assert screen.app._tier0._get_provider() is screen.provider
    screen.app._tier0.close()
    screen.provider.close.assert_called_once_with(timeout_s=0)


def seed_stale_ocr(monkeypatch):
    from freefall.capture.displays import pick_display

    rect = (-100, 0, 500, 400)
    monkeypatch.setattr(ocr, "_foreground", lambda: (HWND, rect))
    stale = ocr.OCRBox("Save", (20, 10, 60, 30), tier="winrt_full")
    ocr._prefetched = ocr._Prefetch(HWND, time.monotonic(), 5, pick_display(0), rect, (600, 400),
                                    (0, 0, 600, 400), (stale,))
    ocr._OCR_CACHE.put("old", "winrt_full", "stale", [stale])
    assert ocr._OCR_CACHE.get("old", "winrt_full", "stale") == [stale]
    invalidations = Mock(wraps=ocr.invalidate_cache)
    monkeypatch.setattr(ocr, "invalidate_cache", invalidations)
    return invalidations


@pytest.mark.parametrize("case,status,reason", [
    ("disabled", "disabled", "uia_target_disabled"),
    ("duplicate", "ambiguous", "uia_target_ambiguous"),
    ("recheck-disabled", "disabled", "uia_target_disabled"),
    ("recheck-duplicate", "ambiguous", "uia_target_ambiguous"),
    ("renamed", "identity_mismatch", "uia_target_mismatch"),
    ("renamed-timeout", "identity_mismatch", "uia_target_mismatch"),
    ("renamed-error", "identity_mismatch", "uia_target_mismatch"),
    ("unsafe-ok", "identity_mismatch", "uia_target_mismatch"),
    ("point", "identity_mismatch", "uia_target_mismatch"),
    ("rescan-disabled", "disabled", "uia_target_disabled"),
    ("rescan-duplicate", "ambiguous", "uia_target_ambiguous"),
])
def test_negation_blocks_ocr_and_erases_prefetch_and_frame_cache(screen, monkeypatch, case, status, reason):
    invalidations = seed_stale_ocr(monkeypatch)
    disabled = snapshot(replace(TARGET, is_enabled=False))
    duplicate = snapshot(TARGET, replace(UPDATED, name="  ＳＡＶＥ  ", runtime_id=(2,)))
    if case in {"disabled", "duplicate"}:
        screen.provider.snapshot.return_value = disabled if case == "disabled" else duplicate
    elif case.startswith("recheck"):
        screen.provider.revalidate.return_value = uia.RevalidateResult(status)
    elif case.startswith("rescan"):
        screen.provider.snapshot.side_effect = [snapshot(TARGET), disabled if case.endswith("disabled") else duplicate]
        screen.provider.revalidate.return_value = uia.RevalidateResult("missing")
    elif case.startswith("renamed"):
        screen.provider.revalidate.return_value = uia.RevalidateResult("renamed")
        second = {"renamed": snapshot(status="empty_tree"), "renamed-timeout": snapshot(status="timeout"),
                  "renamed-error": RuntimeError()}[case]
        screen.provider.snapshot.side_effect = [snapshot(TARGET), second]
    elif case == "point":
        screen.provider.verify_point.return_value = uia.RevalidateResult("missing")
    else:
        screen.provider.revalidate.return_value = uia.RevalidateResult("ok", replace(UPDATED, name="Send"))
    result = screen.run()
    assert not result.ok and result.meta["status"] == status and result.meta["blocked"]
    assert not result.meta["ocr"] and result.meta["tier"] == "uia_tier0"
    if case in {"disabled", "duplicate"}:
        screen.provider.revalidate.assert_not_called()
        assert result.error == ("目标「Save」当前处于禁用状态，未点击。" if case == "disabled"
                                else "找到多个同名目标，请指定位置")
    invalidations.assert_any_call(reason=reason)
    assert ocr._prefetched is None and ocr._OCR_CACHE.get("old", "winrt_full", "stale") is None
    assert not screen.presses()
    assert_no_ocr(screen)


@pytest.mark.parametrize("status", ["missing", "drifted"])
def test_changed_target_forces_first_ocr_pass_to_bypass_both_caches(screen, monkeypatch, status):
    invalidations = seed_stale_ocr(monkeypatch)
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(status="empty_tree")]
    screen.provider.revalidate.return_value = uia.RevalidateResult(status)
    search = Mock(wraps=ocr.search_text)
    monkeypatch.setattr(ocr, "search_text", search)
    monkeypatch.setattr(ocr._OCR_CACHE, "get", Mock(side_effect=AssertionError("stale frame read")))
    assert_ocr_click(screen, screen.run())
    invalidations.assert_any_call(reason="uia_target_changed")
    ocr.take_prefetched_match.assert_not_called()
    ocr._OCR_CACHE.get.assert_not_called()
    assert search.call_args_list[0].kwargs["bypass_cache"] is True


@pytest.mark.parametrize("focused", [None, 0, False, HWND + 1])
def test_invalid_focus_result_blocks_all_input(screen, focused):
    _win32.focus_window_at.return_value = focused
    result = screen.run()
    assert not result.ok and result.meta["status"] == "identity_mismatch"
    screen.provider.verify_point.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_no_ocr(screen)


@pytest.mark.parametrize("failure", ["missing", "disabled", "timeout", "blocked_integrity", "unknown_integrity", "unsupported"])
@pytest.mark.parametrize("press", [1, 2])
def test_double_click_hit_test_before_each_down_rejects_failed_press(screen, failure, press):
    _win32.focus_window_at.return_value = True
    order = Mock()
    order.attach_mock(_win32.focus_window_at, "focus")
    order.attach_mock(screen.provider.verify_point, "point")
    order.attach_mock(screen.mouse.post, "post")
    screen.provider.verify_point.side_effect = (
        [uia.RevalidateResult("ok", UPDATED)] * (press - 1) + [uia.RevalidateResult(failure)]
    )
    result = screen.run("双击Save")
    assert not result.ok and result.meta["blocked"] and not result.meta["ocr"]
    if failure == "blocked_integrity":
        assert result.meta["uipi_blocked"] and "UIPI" in result.error
    elif failure == "unknown_integrity":
        assert result.meta["status"] == failure
    sequence = [c.args[0].kind if c[0] == "post" else c[0] for c in order.method_calls]
    assert sequence == ["focus", "mouse_move"] + ["point", "mouse_down", "mouse_up"] * (press - 1) + ["point"]
    assert screen.presses() == [(*UPDATED.rect.center, "left")] * (press - 1)
    assert_no_ocr(screen)


@pytest.mark.parametrize("stage", ["focus", "move", "verify", "release"])
@pytest.mark.parametrize("reason", ["uipi_blocked", "occluded", "session_cancelled"])
def test_window_and_epoch_checks_after_focus_and_on_both_presses(screen, stage, reason):
    def change():
        if reason == "session_cancelled":
            screen.app.cancel_session()
        else:
            _win32.inspect_window_at.return_value = (
                {"hwnd": HWND, "uipi_blocked": True} if reason == "uipi_blocked" else {"hwnd": HWND + 1}
            )

    def focus(*args):
        if stage == "focus":
            change()
        return HWND

    def post(event):
        if (stage, event.kind) in {("move", "mouse_move"), ("release", "mouse_up")}:
            change()

    def verify(*args, **kwargs):
        if stage == "verify":
            change()
        return uia.RevalidateResult("ok", UPDATED)

    _win32.focus_window_at.side_effect = focus
    screen.mouse.post.side_effect = post
    screen.provider.verify_point.side_effect = verify
    result = screen.run("双击Save")
    assert not result.ok
    assert screen.presses() == [(*UPDATED.rect.center, "left")] * (stage == "release")
    assert screen.provider.verify_point.call_count == int(stage in {"verify", "release"})
    if stage == "focus":
        screen.mouse.post.assert_not_called()
    if reason == "uipi_blocked":
        assert result.meta["uipi_blocked"]
    assert_no_ocr(screen)


def test_escape_during_async_point_verification_is_responsive(screen):
    switch = KillSwitch()
    started, release = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        started.set()
        release.wait(3)
        return uia.RevalidateResult("ok", UPDATED)

    screen.provider.verify_point.side_effect = slow

    async def run():
        pending = asyncio.create_task(screen.app.run_screen_task("点击Save", live=True, killswitch=switch))
        try:
            async with asyncio.timeout(2):
                while not started.is_set():
                    await asyncio.sleep(0.005)
            assert not switch.on_escape(1.0)
            assert switch.on_escape(1.1)
            return await asyncio.wait_for(pending, 0.3)
        finally:
            release.set()

    result = asyncio.run(run())
    assert not result.ok and result.meta["reason"] == "emergency_stop"
    assert not screen.presses()
    assert_no_ocr(screen)


@pytest.mark.parametrize("hit_button", [False, True])
def test_explorer_primary_label_anchor_routes_as_parent_row(screen, hit_button):
    _win32.inspect_foreground_window.return_value = replace(WINDOW, root_class_name="CabinetWClass")
    row = replace(TARGET, control_type="ListItem", rect=uia.Rect(300, 100, 1200, 140))
    label = replace(row, control_type="Edit", rect=uia.Rect(320, 105, 440, 135), runtime_id=(7,),
                    automation_id="System.ItemNameDisplay")
    button = replace(label, name="More", control_type="Button", runtime_id=(8,), automation_id="more")
    root = object()
    backend = Mock()
    backend.window_info.return_value = (HWND, os.getpid() + 1)
    backend.integrity_status.return_value = "allowed"
    backend.identity.return_value = (HWND, os.getpid() + 1)
    backend.container.return_value = ((10,), "Window:explorer")
    backend.root.return_value = root
    backend.children.side_effect = lambda elem, check: iter({root: (row,), row: (label, button)}.get(elem, ()))
    backend.candidate.side_effect = lambda element: element
    backend.element_from_point.return_value = button if hit_button else label
    backend.parent.return_value = row
    with Tier0Provider(backend=backend) as provider:
        screen.factory.return_value = provider
        result = screen.run()
        assert backend.root.call_count == 2
        assert backend.element_from_point.call_args.args[:2] == (380, 120)
        if hit_button:
            assert not result.ok and result.meta["status"] == "identity_mismatch"
            assert not screen.presses()
            backend.parent.assert_not_called()
        else:
            assert result.ok and screen.presses() == [(380, 120, "left")]
            assert result.meta["x"] != row.rect.center[0]
            backend.parent.assert_called_once()
    assert_no_ocr(screen)


@pytest.mark.parametrize("field,invalid", [
    ("uia_tier0_budget_ms", [True, 20.0, 19, 49, 401, 2000, 2001, "400"]),
    ("uia_tier0_negative_cache_s", [False, -0.1, 300.01, float("nan"), float("inf"), "1"]),
])
def test_tier0_config_rejects_invalid_values(field, invalid):
    for value in invalid:
        with pytest.raises(ValueError, match=field):
            config.Config(**{field: value})


@pytest.mark.parametrize("raw_ms,raw_ttl,expected", [
    ("20", "0", (50, 0.0)), ("50", "1.25", (50, 1.25)),
    ("2001", "999", (400, 300.0)), ("0", "-1", (50, 0.0)),
    ("broken", "nan", (400, 20.0)), ("3.14", "inf", (400, 20.0)),
])
def test_tier0_cwd_untrusted_and_env_safely_parsed(monkeypatch, tmp_path, raw_ms, raw_ttl, expected):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    config.CWD_CONFIG.write_text("uia-tier0-budget-ms = 350\nuia_tier0_negative_cache_s = 12", encoding="utf-8")
    monkeypatch.delenv("FREEFALL_UIA_TIER0_BUDGET_MS", raising=False)
    monkeypatch.delenv("FREEFALL_UIA_TIER0_NEGATIVE_CACHE_S", raising=False)
    defaults = config.load_config()
    assert (defaults.uia_tier0_budget_ms, defaults.uia_tier0_negative_cache_s) == (400, 20.0)
    trusted = config.load_config(config.CWD_CONFIG)
    assert (trusted.uia_tier0_budget_ms, trusted.uia_tier0_negative_cache_s) == (350, 12.0)
    monkeypatch.setenv("FREEFALL_UIA_TIER0_BUDGET_MS", raw_ms)
    monkeypatch.setenv("FREEFALL_UIA_TIER0_NEGATIVE_CACHE_S", raw_ttl)
    cfg = config.load_config()
    assert (cfg.uia_tier0_budget_ms, cfg.uia_tier0_negative_cache_s) == expected


def test_single_deadline_includes_rescan_focus_and_second_press(screen, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(
        monotonic=lambda: now[0], perf_counter=time.perf_counter, sleep=time.sleep,
    ))
    screen.app.config.uia_tier0_budget_ms = 320
    screen.app.config.uia_tier0_negative_cache_s = 1.5
    screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(TARGET)]
    screen.provider.revalidate.side_effect = [
        uia.RevalidateResult("missing"), uia.RevalidateResult("ok", UPDATED),
    ]

    def verify(*args, **kwargs):
        now[0] += 0.18
        return uia.RevalidateResult("ok", UPDATED)

    # Advance the simulated clock during the interruptible inter-press gap too.
    async def sleep(seconds, guard):
        now[0] += seconds
        return guard.stopped

    monkeypatch.setattr(controller, "_async_interruptible_sleep", sleep)
    screen.provider.verify_point.side_effect = verify
    result = screen.run("双击Save")
    assert not result.ok and result.meta["status"] == "timeout"
    screen.factory.assert_called_once_with(negative_cache_ttl_s=1.5)
    assert screen.provider.method_calls == lookup_calls(100.32, TARGET) + lookup_calls(100.32, TARGET, UPDATED, 2)
    assert screen.presses() == [(*UPDATED.rect.center, "left")]
    assert_no_ocr(screen)


def test_expired_deadline_after_focus_never_dispatches_point(screen, monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(
        monotonic=lambda: 100.0, perf_counter=lambda: elapsed[0],
    ))
    screen.app.config.uia_tier0_budget_ms = 50

    def focus(*args):
        elapsed[0] += 0.06
        return HWND

    _win32.focus_window_at.side_effect = focus
    result = screen.run()
    assert not result.ok and result.meta["status"] == "timeout"
    screen.provider.verify_point.assert_not_called()
    assert not screen.presses()
    assert_no_ocr(screen)


def test_external_cancellation_releases_screen_lookup_notifications(monkeypatch):
    raw = Future()
    assert raw.set_running_or_notify_cancel()
    raw.cancel = Mock(wraps=raw.cancel)
    pool = Mock()
    pool.submit.return_value = raw
    notify = Mock()
    refs = []

    class ObservedEvent(asyncio.Event):
        def __init__(self):
            super().__init__()
            refs.append(weakref.ref(self))

    monkeypatch.setattr(controller, "asyncio", SimpleNamespace(
        get_running_loop=asyncio.get_running_loop, Event=ObservedEvent, wait_for=asyncio.wait_for,
        TimeoutError=asyncio.TimeoutError, CancelledError=asyncio.CancelledError,
    ))

    async def run():
        loop = asyncio.get_running_loop()
        refs.append(weakref.ref(loop))
        loop.call_soon_threadsafe = notify
        task = asyncio.create_task(controller._screen_lookup(pool, SimpleNamespace(stopped=False), Mock()))
        await asyncio.sleep(0)
        pool.submit.assert_called_once()
        task.cancel("external stop")
        with pytest.raises(asyncio.CancelledError, match="external stop"):
            await task
        raw.cancel.assert_called_once_with()
        assert raw.running()

    asyncio.run(run())
    gc.collect()
    assert len(refs) == 2 and all(ref() is None for ref in refs)
    raw.set_result(snapshot(TARGET))
    notify.assert_not_called()


def test_deadline_includes_executor_scheduling_and_cancels_queued_work():
    from concurrent.futures import ThreadPoolExecutor

    started, release = threading.Event(), threading.Event()
    operation = Mock()

    def block():
        started.set()
        release.wait(2)

    async def run(pool):
        with pytest.raises(TimeoutError) as caught:
            await controller._screen_lookup(pool, SimpleNamespace(stopped=False), operation,
                                            deadline=time.monotonic() + 0.025)
        assert type(caught.value) is TimeoutError

    with ThreadPoolExecutor(1) as pool:
        pool.submit(block)
        try:
            assert started.wait(1)
            asyncio.run(run(pool))
        finally:
            release.set()
    operation.assert_not_called()


@pytest.mark.parametrize("during_wait", [False, True])
@pytest.mark.parametrize("status", [
    "blocked_integrity", "unknown_integrity", "disabled", "ambiguous", "identity_mismatch", "renamed",
    "permission_error",
])
def test_overdue_snapshot_veto_survives_executor_and_router(screen, monkeypatch, status, during_wait):
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter))
    future = Future()
    assert future.set_running_or_notify_cancel()
    future.cancel = Mock(wraps=future.cancel)

    def complete():
        now[0] += 1
        if status == "permission_error":
            future.set_exception(PermissionError())
        else:
            future.set_result(snapshot(status=status))

    def schedule(operation):
        if not during_wait:
            complete()
        return future

    async def expire_wait(waiter, timeout):
        assert 0 < timeout <= 0.015
        complete()
        return await asyncio.wait_for(waiter, timeout=0)

    # Hold the event notification even after the underlying Future has finished.
    loop = Mock()
    pool = Mock()
    pool.submit.side_effect = schedule
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    monkeypatch.setattr(controller, "asyncio", SimpleNamespace(
        run=asyncio.run, get_running_loop=lambda: loop, Event=asyncio.Event,
        wait_for=expire_wait, TimeoutError=asyncio.TimeoutError,
    ))
    result = screen.run()
    expected = "blocked_integrity" if status == "permission_error" else status
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == expected
    loop.call_soon_threadsafe.assert_called_once()
    assert future.done() and not future.cancelled()
    future.cancel.assert_not_called()
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("stage", ["snapshot", "revalidate", "verify_point"])
@pytest.mark.parametrize("status", sorted(uia.SAFETY_VETO_STATUSES))
def test_completed_safety_veto_past_deadline_survives_all_stages(screen, monkeypatch, stage, status):
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter))

    def overdue(*args, **kwargs):
        now[0] = kwargs["deadline"] + 1
        return snapshot(status=status) if stage == "snapshot" else uia.RevalidateResult(status)

    def schedule(operation):
        future = Future()
        future.set_result(operation())
        return future

    pool = Mock()
    pool.submit.side_effect = schedule
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    getattr(screen.provider, stage).side_effect = overdue
    result = screen.run()
    expected = "identity_mismatch" if status == "renamed" and stage != "snapshot" else status
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == expected
    assert_no_ocr(screen)
    assert not screen.presses()


@pytest.mark.parametrize("stage", ["revalidate", "verify_point"])
def test_queued_pre_click_timeout_cancels_work_and_blocks_ocr(screen, monkeypatch, stage):
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter))
    queued = Future()

    def schedule(operation):
        if operation.func is getattr(screen.provider, stage):
            now[0] += 1
            return queued
        completed = Future()
        completed.set_result(operation())
        return completed

    pool = Mock()
    pool.submit.side_effect = schedule
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    result = screen.run()
    assert queued.cancelled()
    getattr(screen.provider, stage).assert_not_called()
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == "timeout"
    assert_no_ocr(screen)
    assert not screen.presses()


@pytest.mark.parametrize("stage", ["revalidate", "verify_point"])
def test_running_future_at_deadline_fails_closed_without_waiting_for_worker(screen, monkeypatch, stage):
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter))
    running = []

    def schedule(operation):
        future = Future()
        if len(running) == 2 and operation.func is not getattr(screen.provider, stage):
            future.set_result(operation())
            return future
        assert future.set_running_or_notify_cancel()
        future.cancel = Mock(wraps=future.cancel)
        running.append(future)
        now[0] += 1
        return future

    pool = Mock()
    pool.submit.side_effect = schedule
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    guard = SimpleNamespace(stopped=False)
    with pytest.raises(controller._InFlightTimeoutError):
        asyncio.run(controller._screen_lookup(pool, guard, Mock(), now[0] + 0.1))
    verdict = asyncio.run(controller._Tier0Router._call(pool, guard, Mock(), now[0] + 0.1))
    assert verdict.status == "unknown_integrity" and verdict.error == "InFlightTimeout"
    result = screen.run()
    assert not result.ok and result.meta["status"] == "unknown_integrity"
    assert result.meta["blocked"] and result.meta["ocr"] is False
    assert len(running) == 3
    for future in running:
        future.cancel.assert_called_once()
        assert future.running() and not future.done()
        future.set_result(snapshot(status="blocked_integrity"))  # Loop already closed.
    assert_no_ocr(screen)
    if stage == "revalidate":
        screen.mouse.post.assert_not_called()
    else:
        assert [event.kind for (event,), _ in screen.mouse.post.call_args_list] == ["mouse_move"]


@pytest.mark.parametrize("exc", [TimeoutError, controller._InFlightTimeoutError])
def test_snapshot_call_returns_published_veto_on_outer_timeout(monkeypatch, exc):
    gate = uia.SnapshotOutcomeGate()

    async def timeout(*args):
        gate.publish_veto("disabled")
        raise exc

    monkeypatch.setattr(controller, "_screen_lookup", timeout)
    result = asyncio.run(controller._Tier0Router._call(
        None, None, None, 0, fail_closed_timeout=False, outcome_gate=gate,
    ))
    assert result == uia.RevalidateResult("disabled", error="VetoPublished")


@pytest.mark.parametrize("status", ["blocked_integrity", "unknown_integrity"])
def test_mta_veto_blocks_ocr_while_outer_snapshot_future_is_running(screen, monkeypatch, status):
    backend = Mock()
    backend.window_info.return_value = (HWND, WINDOW.pid)
    backend.integrity_status.return_value = "unknown" if status == "unknown_integrity" else status
    monkeypatch.setattr(uia, "_integrity_status", lambda pid: "allowed")
    screen.app.config.uia_tier0_budget_ms = 150
    release, stalled = threading.Event(), threading.Event()
    pool = controller.ThreadPoolExecutor(max_workers=2)
    submit = pool.submit
    futures = []

    def stall_return(operation):
        result = operation()
        assert result.status == operation.keywords["outcome_gate"].veto_status == status
        stalled.set()
        assert release.wait(3)
        return result

    def schedule(operation):
        future = submit(stall_return, operation)
        future.cancel = Mock(wraps=future.cancel)
        futures.append(future)
        return future

    monkeypatch.setattr(pool, "submit", schedule)
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    with Tier0Provider(backend=backend) as provider, pool:
        screen.factory.return_value = provider
        try:
            result = screen.run()
            future, = futures
            assert stalled.is_set() and future.running() and not future.done()
            future.cancel.assert_called_once()
            assert not result.ok and result.meta["blocked"] and result.meta["status"] == status
            assert result.meta["ocr"] is False
            assert_no_ocr(screen)
            screen.mouse.post.assert_not_called()
        finally:
            release.set()
        assert future.result(timeout=2).status == status


def test_snapshot_timeout_result_rechecks_published_veto(screen, monkeypatch):
    def timeout(hwnd, *, deadline, generation, outcome_gate):
        outcome_gate.publish_veto("blocked_integrity")
        return snapshot(status="timeout")

    screen.provider.snapshot.side_effect = timeout
    invalidate = Mock()
    monkeypatch.setattr(controller, "_invalidate_tier0", invalidate)
    result = screen.run()
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == "blocked_integrity"
    invalidate.assert_not_called()
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("during_probe", [False, True])
@pytest.mark.parametrize("wgc", [False, True])
@pytest.mark.parametrize("status", ["blocked_integrity", "unknown_integrity"])
def test_late_snapshot_veto_after_timeout_claim_blocks_capture(screen, monkeypatch, status, wgc, during_probe):
    screen.capture.supports_wgc_frame = wgc

    def timeout(hwnd, *, deadline, generation, outcome_gate):
        outcome_gate.claim_timeout_fallback = Mock(wraps=outcome_gate.claim_timeout_fallback)
        return snapshot(status="timeout")

    def publish():
        gate = screen.provider.snapshot.call_args.kwargs["outcome_gate"]
        gate.claim_timeout_fallback.assert_called_once_with()
        assert gate.veto_status is None
        gate.publish_veto(status)

    def before_capture(prefer):
        if not during_probe:
            publish()
        return screen.capture

    def probe(pid):
        if during_probe:
            publish()
        return "allowed"

    integrity = Mock(side_effect=probe)
    monkeypatch.setattr(uia, "_integrity_status", integrity)
    screen.provider.snapshot.side_effect = timeout
    make = Mock(side_effect=before_capture)
    monkeypatch.setattr("freefall.capture.backends.make_backend", make)
    result = screen.run()
    make.assert_called_once_with("auto")
    assert integrity.call_count == int(during_probe)
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == status
    assert result.meta["ocr"] is False
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


@pytest.fixture(params=["blocked_integrity", "unknown_integrity"])
def late_veto(screen, monkeypatch, request):
    screen.provider.snapshot.return_value = snapshot(status="timeout")
    monkeypatch.setattr(uia, "_integrity_status", lambda pid: "allowed")

    def publish():
        screen.capture.grab.assert_called_once()
        gate = screen.provider.snapshot.call_args.kwargs["outcome_gate"]
        assert gate.veto_status is None
        gate.publish_veto(request.param)

    return request.param, publish


def assert_late_veto(result, status):
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == status
    assert result.meta["tier"] == "uia_tier0" and result.meta["ocr"] is False
    assert result.meta["reason"] == ("uipi_blocked" if status == "blocked_integrity" else status)


@pytest.mark.parametrize("stage", ["search", "rerank"])
def test_late_veto_skips_queued_ocr_worker(screen, monkeypatch, late_veto, stage):
    status, publish = late_veto
    search = Mock(wraps=ocr.search_text)
    rerank = Mock(return_value=None)
    monkeypatch.setattr(ocr, "search_text", search)
    monkeypatch.setattr(controller, "_rerank_ocr_frame", rerank)
    if stage == "rerank":
        search.return_value = ocr.OCRResult("empty")

    # Occupy the only worker until the operation is actually in its queue.
    pool = controller.ThreadPoolExecutor(max_workers=1)
    submit = pool.submit
    queued = threading.Event()

    def publish_when_queued():
        assert queued.wait(3)
        publish()

    def schedule(operation, *args):
        if queued.is_set() or not screen.capture.grab.called or (stage == "rerank" and not search.called):
            return submit(operation, *args)
        publisher = submit(publish_when_queued)
        pending = submit(operation, *args)
        assert not pending.running() and not pending.done()
        queued.set()
        publisher.result(timeout=3)
        return pending

    monkeypatch.setattr(pool, "submit", schedule)
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    with pool:
        result = screen.run("点击保存" if stage == "rerank" else "点击Save")
    assert queued.is_set()
    assert search.call_count == (1 if stage == "rerank" else 0)
    rerank.assert_not_called()
    screen.winrt.assert_not_called()
    screen.rapid.assert_not_called()
    _win32.focus_window_at.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_late_veto(result, status)


@pytest.mark.parametrize("stage", ["search", "rerank"])
def test_late_veto_discards_running_ocr_match(screen, monkeypatch, late_veto, stage):
    status, publish = late_veto
    search = ocr.search_text
    observations = []

    def winrt(*args, **kwargs):
        publish()
        return screen.winrt.return_value

    def recognize(*args, **kwargs):
        result = search(*args, **kwargs)
        observations.append((result.match, kwargs["cancelled"]()))
        return result

    def rerank(*args, **kwargs):
        publish()
        return SimpleNamespace(x=320, y=160, matched_text="保存")

    if stage == "search":
        screen.winrt.side_effect = winrt
        monkeypatch.setattr(ocr, "search_text", recognize)
    else:
        monkeypatch.setattr(ocr, "search_text", Mock(return_value=ocr.OCRResult("empty")))
        monkeypatch.setattr(controller, "_rerank_ocr_frame", rerank)
    result = screen.run("点击保存" if stage == "rerank" else "点击Save")
    if stage == "search":
        screen.winrt.assert_called_once()
        (match, cancelled), = observations
        assert match is not None and cancelled is True
    _win32.focus_window_at.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert_late_veto(result, status)


@pytest.mark.parametrize("stage", ["before_focus", "focus", "mouse_move", "mouse_up"])
def test_late_veto_stops_ocr_click_before_next_press(screen, monkeypatch, late_veto, stage):
    status, publish = late_veto
    decide = _win32.decide_click_count_at

    def before_focus(*args, **kwargs):
        decision = decide(*args, **kwargs)
        publish()
        return decision

    def focus(x, y):
        publish()
        return HWND

    def post(event):
        if event.kind == stage and len(screen.presses()) <= 1:
            publish()

    if stage == "before_focus":
        monkeypatch.setattr(_win32, "decide_click_count_at", before_focus)
    elif stage == "focus":
        _win32.focus_window_at.side_effect = focus
    else:
        screen.mouse.post.side_effect = post
    result = screen.run("双击Save" if stage == "mouse_up" else "点击Save")
    screen.winrt.assert_called_once()
    assert _win32.focus_window_at.call_count == int(stage != "before_focus")
    if stage == "mouse_up":
        assert screen.presses() == [(*OCR_POINT, "left")]
        assert [e.kind for (e,), _ in screen.mouse.post.call_args_list] == ["mouse_move", "mouse_down", "mouse_up"]
    else:
        assert screen.presses() == []
        assert screen.mouse.post.call_count == int(stage == "mouse_move")
    assert_late_veto(result, status)


def test_real_electron_traversal_timeout_advances_breaker_and_allows_fresh_ocr(screen, monkeypatch):
    invalidations = seed_stale_ocr(monkeypatch)
    search = Mock(wraps=ocr.search_text)
    monkeypatch.setattr(ocr, "search_text", search)
    integrity = Mock(return_value="allowed")
    monkeypatch.setattr(uia, "_integrity_status", integrity)
    backend = Mock()
    backend.window_info.return_value = (HWND, WINDOW.pid, "Electron")
    backend.is_explorer_window.return_value = False
    backend.integrity_status.return_value = "allowed"
    release = threading.Event()

    def slow_root(hwnd, remaining_ms):
        assert release.wait(3)
        return None

    backend.root.side_effect = slow_root
    screen.app.config.uia_tier0_budget_ms = 150
    with Tier0Provider(backend=backend, failure_threshold=1) as provider:
        screen.factory.return_value = provider
        try:
            assert_ocr_click(screen, screen.run())
            backend.root.assert_called_once()
            with provider._slot:
                req = provider._active
                assert req.outcome_gate.veto_status is None
                assert provider._slot.wait_for(lambda: req.future.cancelled(), timeout=1)
                assert provider._windows[HWND, WINDOW.pid].failures == 1
            assert provider.snapshot(HWND).status == "circuit_open"
        finally:
            release.set()
    invalidations.assert_any_call(reason="uia_target_changed")
    assert ocr._prefetched is None and ocr._OCR_CACHE.get("old", "winrt_full", "stale") is None
    ocr.take_prefetched_match.assert_not_called()
    screen.capture.grab.assert_called_once()
    assert integrity.call_args_list == [call(WINDOW.pid)] * 2
    assert search.call_args.kwargs["bypass_cache"] is True


@pytest.mark.parametrize("in_flight", [False, True])
def test_snapshot_timeout_invalidates_stale_cache_and_runs_fresh_gated_ocr(screen, monkeypatch, in_flight):
    invalidations = seed_stale_ocr(monkeypatch)
    search = Mock(wraps=ocr.search_text)
    monkeypatch.setattr(ocr, "search_text", search)
    gate = Mock(wraps=controller._ocr_integrity_veto)
    monkeypatch.setattr(controller, "_ocr_integrity_veto", gate)
    integrity = Mock(return_value="allowed")
    monkeypatch.setattr(uia, "_integrity_status", integrity)
    release, finished = threading.Event(), threading.Event()
    order = Mock()
    order.attach_mock(gate, "gate")
    order.attach_mock(screen.capture.grab, "grab")
    order.attach_mock(search, "search")

    def slow_snapshot(*args, **kwargs):
        if in_flight:
            release.wait(3)
        finished.set()
        return snapshot(status="timeout")

    screen.provider.snapshot.side_effect = slow_snapshot
    try:
        assert_ocr_click(screen, screen.run())
        assert finished.is_set() is not in_flight
    finally:
        release.set()
    screen.provider.snapshot.assert_called_once()
    screen.provider.revalidate.assert_not_called()
    invalidations.assert_any_call(reason="uia_target_changed")
    assert ocr._prefetched is None and ocr._OCR_CACHE.get("old", "winrt_full", "stale") is None
    ocr.take_prefetched_match.assert_not_called()
    assert [c[0] for c in order.method_calls] == ["gate", "grab", "gate", "search"]
    assert gate.call_args_list == [call(WINDOW, WINDOW, expected_hwnd=HWND, expected_pid=WINDOW.pid)] * 2
    assert integrity.call_args_list == [call(WINDOW.pid)] * 2
    assert search.call_args.kwargs["bypass_cache"] is True


def test_veto_completing_during_failed_cancel_is_preserved(screen, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter))
    future = Future()
    assert future.set_running_or_notify_cancel()
    cancel = future.cancel

    def complete_and_cancel():
        future.set_result(snapshot(status="disabled"))
        return cancel()

    def schedule(operation):
        now[0] += 1
        return future

    future.cancel = Mock(side_effect=complete_and_cancel)
    pool = Mock()
    pool.submit.side_effect = schedule
    monkeypatch.setattr(controller, "ThreadPoolExecutor", Mock(return_value=pool))
    result = screen.run()
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == "disabled"
    future.cancel.assert_called_once()
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("tier0", ["timeout", "off"])
@pytest.mark.parametrize("case", [
    "no_foreground_window", "unknown_integrity", "no_hwnd", "no_pid", "uipi", "unknown", "blocked_integrity",
])
def test_ocr_requires_positive_live_integrity(screen, monkeypatch, tier0, case):
    screen.app.config.uia_tier0_enabled = tier0 != "off"
    live = WINDOW
    if case in {"no_foreground_window", "unknown_integrity"}:
        live = replace(WINDOW, blocked_reason=case)
    elif case == "no_hwnd":
        live = replace(WINDOW, hwnd=0, root_hwnd=0)
    elif case == "no_pid":
        live = replace(WINDOW, pid=0)
    elif case == "uipi":
        live = replace(WINDOW, uipi_blocked=True)
    else:
        monkeypatch.setattr(uia, "_integrity_status", lambda pid: case)

    def expire(*args, **kwargs):
        _win32.inspect_foreground_window.return_value = live
        return snapshot(status="timeout")

    if tier0 == "timeout" and case != "no_hwnd":
        screen.provider.snapshot.side_effect = expire
    else:
        _win32.inspect_foreground_window.return_value = live
    result = screen.run()
    expected = "blocked_integrity" if case in {"uipi", "blocked_integrity"} else "unknown_integrity"
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == expected
    if tier0 == "timeout" and case != "no_hwnd":
        screen.provider.snapshot.assert_called_once()
    else:
        screen.factory.assert_not_called()
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("live,guide", [(True, True), (False, False), (True, False)])
@pytest.mark.parametrize("case", [
    "uipi", "hud_empty", "hud_self", "missing_pid", "null_pid", "zero_pid", "bool_pid", "unknown",
])
def test_no_prefetch_or_capture_without_positive_integrity(screen, monkeypatch, live, guide, case):
    screen.app.config.uia_tier0_enabled = False
    screen.capture.supports_wgc_frame = True
    current = WINDOW
    if case == "uipi":
        current = replace(WINDOW, uipi_blocked=True)
    elif case.startswith("hud"):
        current = replace(WINDOW, pid=os.getpid(), blocked_reason="self_process")
        if case == "hud_self":
            monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (current, (0, 0, 20, 20)))
    elif case == "missing_pid":
        current = SimpleNamespace(hwnd=HWND)
    elif case == "unknown":
        monkeypatch.setattr(uia, "_integrity_status", lambda pid: "unknown")
    else:
        current = replace(WINDOW, pid={"null_pid": None, "zero_pid": 0, "bool_pid": True}[case])
    _win32.inspect_foreground_window.return_value = current
    callback = Mock()
    result = screen.run(live=live, guide=guide, on_guide=callback)
    assert not result.ok and result.meta["blocked"] and result.meta["ocr"] is False
    assert result.meta["status"] == ("blocked_integrity" if case == "uipi" else "unknown_integrity")
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()
    callback.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("root_hwnd", True), ("root_hwnd", -1), ("root_hwnd", 0),
    ("pid", None), ("pid", 0), ("pid", True), ("pid", os.getpid()),
])
def test_ocr_gate_requires_valid_initial_identity(monkeypatch, field, value):
    monkeypatch.setattr(uia, "_integrity_status", lambda pid: "allowed")
    initial = replace(WINDOW, hwnd=0, **{field: value})
    assert controller._ocr_integrity_veto(initial, WINDOW) == "unknown_integrity"
    assert controller._ocr_integrity_veto(WINDOW, replace(WINDOW, pid=WINDOW.pid + 1)) == "window_changed"
    assert controller._ocr_integrity_veto(initial, replace(WINDOW, uipi_blocked=True)) == "blocked_integrity"


@pytest.mark.parametrize("change", ["foreground", "reuse", "same_pid", "hud"])
@pytest.mark.parametrize("stage", ["prefetch", "cached", "capture", "post_capture"])
@pytest.mark.parametrize("wgc", [False, True])
def test_allowed_window_switch_aborts_ocr_at_each_gate(screen, monkeypatch, change, stage, wgc):
    screen.app.config.uia_tier0_enabled = False
    screen.capture.supports_wgc_frame = wgc
    search = Mock()
    monkeypatch.setattr(ocr, "search_text", search)
    live = [WINDOW]
    other = replace(WINDOW, pid=WINDOW.pid if change == "same_pid" else WINDOW.pid + 1,
                    root_hwnd=HWND if change == "reuse" else HWND + 1)
    if change == "hud":
        _win32.inspect_foreground_window.return_value = replace(WINDOW, pid=os.getpid())
        monkeypatch.setattr(_win32, "inspect_ocr_target", lambda: (live[0], (0, 0, 100, 100)))
    else:
        _win32.inspect_foreground_window.side_effect = lambda: live[0]
    integrity = Mock(return_value="allowed")
    monkeypatch.setattr(uia, "_integrity_status", integrity)
    lease = Mock(image=screen.capture.grab.return_value)

    def backend(prefer):
        if stage == "prefetch":
            live[0] = other
        return screen.capture

    def take(*args):
        if stage in {"cached", "capture"}:
            live[0] = other
        if stage == "cached":
            return ocr.OCRBox("Save", (10, 10, 20, 20)), (600, 400)
        return None

    def grab(*args):
        live[0] = other
        return lease if wgc else screen.capture.grab.return_value

    monkeypatch.setattr("freefall.capture.backends.make_backend", backend)
    ocr.take_prefetched_match.side_effect = take
    screen.capture.grab.side_effect = screen.capture.grab_frame.side_effect = grab
    result = screen.run()
    assert not result.ok and result.meta["cancelled"] and result.meta["reason"] == "window_changed"
    assert integrity.call_args == call(other.pid)
    assert ocr.take_prefetched_match.call_count == int(stage != "prefetch")
    assert screen.capture.grab_frame.call_count == int(wgc and stage == "post_capture")
    assert screen.capture.grab.call_count == int(not wgc and stage == "post_capture")
    assert lease.close.call_count == int(wgc and stage == "post_capture")
    lease.attach_to_image.assert_not_called()
    search.assert_not_called()
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("stage", ["prefetch", "first", "post_first", "retry"])
@pytest.mark.parametrize("wgc", [False, True])
@pytest.mark.parametrize("gone", [False, True])
def test_hud_rechecks_underlying_before_prefetch_and_each_capture(screen, monkeypatch, stage, wgc, gone):
    _win32.inspect_foreground_window.return_value = replace(WINDOW, pid=os.getpid())
    rect = (0, 0, 100, 100)
    stale = (WINDOW, rect)
    changed = None if gone else (replace(WINDOW, uipi_blocked=True), rect)
    checks = {"prefetch": 1, "first": 2, "post_first": 3, "retry": 4}[stage]
    probe = Mock(side_effect=[stale] * checks + [changed])
    monkeypatch.setattr(_win32, "inspect_ocr_target", probe)
    screen.capture.supports_wgc_frame = wgc
    lease = Mock(image=screen.capture.grab.return_value, attach_to_image=lambda image: image)
    screen.capture.grab_frame.return_value = lease
    search = Mock(return_value=ocr.OCRResult("miss"))
    monkeypatch.setattr(ocr, "search_text", search)
    result = screen.run(ocr_wait_s=1)
    assert not result.ok and result.meta["blocked"] and not result.meta["ocr"]
    assert result.meta["status"] == ("unknown_integrity" if gone else "blocked_integrity")
    assert probe.call_count == checks + 1
    assert ocr.take_prefetched_match.call_count == int(stage != "prefetch")
    # Only a frame that also passed the post-capture gate may reach OCR.
    assert search.call_count == int(stage == "retry")
    captured = stage in {"post_first", "retry"}
    assert screen.capture.grab.call_count == int(captured and not wgc)
    assert screen.capture.grab_frame.call_count == int(captured and wgc)
    assert lease.close.call_count == int(captured and wgc)
    screen.mouse.post.assert_not_called()


def test_wgc_miss_rechecks_before_plain_grab(screen):
    screen.capture.supports_wgc_frame = True

    def lose_window(*args):
        _win32.inspect_foreground_window.return_value = replace(WINDOW, pid=None)
        return None

    screen.capture.grab_frame.side_effect = lose_window
    result = screen.run(live=False)
    assert not result.ok and result.meta["status"] == "unknown_integrity"
    screen.capture.grab_frame.assert_called_once()
    screen.capture.grab.assert_not_called()
    screen.mouse.post.assert_not_called()


def test_opening_rechecks_integrity_after_prefetch_miss(screen, monkeypatch):
    monkeypatch.setattr(controller, "open_windows_target", lambda name: (False, "miss"))

    def elevated(*args):
        _win32.inspect_foreground_window.return_value = replace(WINDOW, uipi_blocked=True)
        return None

    ocr.take_prefetched_match.side_effect = elevated
    result = screen.run("打开Save")
    assert not result.ok and result.meta["status"] == "blocked_integrity" and result.meta["ocr"] is False
    ocr.take_prefetched_match.assert_called_once()
    screen.capture.grab.assert_not_called()
    screen.capture.grab_frame.assert_not_called()
    screen.mouse.post.assert_not_called()
    assert not screen.app.memory.pending_open


def test_unknown_revalidation_decision_fails_closed(screen):
    screen.provider.revalidate.return_value = uia.RevalidateResult("occluded")
    result = screen.run()
    assert not result.ok and result.meta["blocked"]
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()


@pytest.mark.parametrize("snap,reason", [
    (snapshot(replace(TARGET, name="Send")), "uia_complete_miss"),
    (snapshot(replace(TARGET, is_offscreen=True)), "uia_complete_miss"),
    (snapshot(), "uia_complete_miss"),
    (snapshot(status="empty_tree"), "uia_empty_tree"),
    (replace(snapshot(status="empty_tree"), negative_cache_hit=True), "uia_negative_cache_hit"),
])
def test_first_miss_or_negative_hit_requires_fresh_ocr(screen, monkeypatch, snap, reason):
    invalidations = seed_stale_ocr(monkeypatch)
    screen.provider.snapshot.return_value = snap
    search = Mock(wraps=ocr.search_text)
    monkeypatch.setattr(ocr, "search_text", search)
    assert_ocr_click(screen, screen.run())
    invalidations.assert_any_call(reason=reason)
    assert ocr._prefetched is None and ocr._OCR_CACHE.get("old", "winrt_full", "stale") is None
    ocr.take_prefetched_match.assert_not_called()
    screen.capture.grab.assert_called_once()
    assert search.call_args_list[0].kwargs["bypass_cache"] is True
    assert (*TARGET.rect.center, "left") not in screen.presses()


@pytest.mark.parametrize("stage", ["snapshot", "rescan", "revalidate", "press"])
def test_unknown_integrity_stops_before_capture_or_press(screen, stage):
    unknown = uia.RevalidateResult("unknown_integrity")
    if stage == "snapshot":
        screen.provider.snapshot.return_value = snapshot(status=unknown.status)
    elif stage == "rescan":
        screen.provider.snapshot.side_effect = [snapshot(TARGET), snapshot(status=unknown.status)]
        screen.provider.revalidate.return_value = uia.RevalidateResult("renamed")
    elif stage == "revalidate":
        screen.provider.revalidate.return_value = unknown
    else:
        screen.provider.verify_point.return_value = unknown
    result = screen.run()
    assert not result.ok and result.meta["status"] == unknown.status
    assert result.meta["blocked"] and not result.meta["ocr"] and result.meta["tier"] == "uia_tier0"
    assert_no_ocr(screen)
    assert not screen.presses()


@pytest.mark.parametrize("configured,seconds", [(1, 0.05), (2000, 0.4)])
def test_mutated_router_config_is_still_bounded(screen, monkeypatch, configured, seconds):
    monkeypatch.setattr(controller, "time", SimpleNamespace(
        monotonic=lambda: 100.0, perf_counter=time.perf_counter, sleep=time.sleep,
    ))
    screen.app.config.uia_tier0_budget_ms = configured
    assert screen.run().ok
    assert screen.provider.snapshot.call_args.kwargs["deadline"] == pytest.approx(100 + seconds)


@pytest.mark.parametrize("pid", [0, os.getpid() + 1])
def test_unresolved_root_process_stops_real_provider_to_controller_route(screen, pid):
    backend = Mock()
    backend.window_info.return_value = (HWND, pid)
    backend.integrity_status.return_value = "unknown"
    with Tier0Provider(backend=backend) as provider:
        screen.factory.return_value = provider
        result = screen.run()
    assert not result.ok and result.meta["blocked"] and result.meta["status"] == "unknown_integrity"
    assert result.meta["tier"] == "uia_tier0" and result.meta["ocr"] is False
    backend.root.assert_not_called()
    assert_no_ocr(screen)
    screen.mouse.post.assert_not_called()
