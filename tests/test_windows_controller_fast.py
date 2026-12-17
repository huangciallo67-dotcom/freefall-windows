import asyncio
import threading
import time
from unittest.mock import Mock

import pytest
from PIL import Image

from freefall.agents import controller as ctrl
from freefall.capture import ocr_win as ocr
from freefall.config import Config
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry


def test_interruptible_sleep_aborts_within_30ms():
    for async_mode in (False, True):
        for event in (threading.Event(), KillSwitch()):
            fired = []

            def trigger():
                fired.append(time.perf_counter())
                if isinstance(event, KillSwitch):
                    event.trigger("test")
                else:
                    event.set()

            async def check():
                asyncio.get_running_loop().call_later(0.005, trigger)
                assert await ctrl._async_interruptible_sleep(1, event)
                return time.perf_counter()

            if async_mode:
                done = asyncio.run(check())
            else:
                timer = threading.Timer(0.005, trigger)
                timer.start()
                assert ctrl._interruptible_sleep(1, event)
                done = time.perf_counter()
                timer.join()
            assert 0 <= done - fired[0] < 0.03


@pytest.fixture
def screen(monkeypatch):
    for key in ("MOVE", "HOLD", "POST"):
        monkeypatch.delenv(f"FREEFALL_CLICK_{key}_MS", raising=False)
    display = DisplayGeometry(1, -1200, 100, 1200, 800, 1.5, True)
    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (1800, 1200))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda idx: display)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer: capture)
    monkeypatch.setattr("freefall._win32.get_active_target_window_rect", lambda: (-1000, 200, -500, 600))
    monkeypatch.setattr("freefall._win32.inspect_window_at", lambda x, y: {})
    monkeypatch.setattr("freefall._win32.focus_window_at", lambda x, y: True)
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    monkeypatch.setattr(ocr, "_run_winrt_pass", lambda img: [ocr.OCRBox("确定", (120, 60, 180, 90))])
    monkeypatch.setattr(ocr, "_run_rapid_pass", Mock(return_value=[]))
    mouse = Mock()
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live: mouse)
    return ctrl.TriAgentController(Config()), mouse


def test_fast_click_timing_and_roi_coordinate_mapping(screen):
    controller, mouse = screen
    for _ in range(2):
        mouse.reset_mock()
        result = asyncio.run(controller.run_screen_task("点击确定", live=True))
        assert result.ok and result.meta["tier"] == "winrt_roi"
        assert result.meta["ocr_ms"] >= 0 and not result.meta["cache_hit"]
        assert 0 < result.meta["click_ms"] < 120
        events = [call.args[0] for call in mouse.post.call_args_list]
        assert [e.kind for e in events] == ["mouse_move", "mouse_down", "mouse_up"]
        for e in events:
            assert abs(e.x + 900) <= 1 and abs(e.y - 250) <= 1


@pytest.mark.parametrize("stop_at", ["mouse_move", "mouse_down"])
def test_stop_during_double_click_releases_button(screen, monkeypatch, stop_at):
    controller, mouse = screen
    switch = KillSwitch()
    for key in ("MOVE", "HOLD", "POST"):
        monkeypatch.setenv(f"FREEFALL_CLICK_{key}_MS", "0")

    def stop(event):
        if event.kind == stop_at:
            switch.trigger("test")

    mouse.post.side_effect = stop
    result = asyncio.run(controller.run_screen_task("双击确定", live=True, killswitch=switch))
    assert not result.ok and "急停" in result.error
    expected = ["mouse_move"]
    if stop_at == "mouse_down":
        expected.extend(["mouse_down", "mouse_up"])
    assert [c.args[0].kind for c in mouse.post.call_args_list] == expected


def test_uipi_and_no_console_flags_preserved(screen, monkeypatch):
    controller, mouse = screen
    monkeypatch.setattr("freefall._win32.inspect_window_at", lambda x, y: {"uipi_blocked": True})
    result = asyncio.run(controller.run_screen_task("点击确定", live=True))
    assert not result.ok and result.meta["uipi_blocked"] and "UIPI" in result.error
    mouse.post.assert_not_called()
    monkeypatch.setattr(ctrl.chatgpt, "find_codex", lambda cfg: "codex")
    monkeypatch.setattr(ctrl.chatgpt, "child_env", lambda exe: {})
    run = Mock(return_value=ctrl.subprocess.CompletedProcess([], 0, "ok", ""))
    monkeypatch.setattr(ctrl.subprocess, "run", run)
    assert controller.run_codex("test").ok
    assert run.call_args.kwargs["creationflags"] & ctrl.subprocess.CREATE_NO_WINDOW


def test_killswitch_aborts_during_slow_ocr_without_clicking(screen, monkeypatch):
    controller, mouse = screen
    switch = KillSwitch()
    started = threading.Event()
    release = threading.Event()

    def slow_ocr(img, query, **kwargs):
        started.set()
        release.wait(0.8)
        return ocr.OCRMatch(query, query, 1.0, 100.0, 100.0, 40.0, 20.0, tier="winrt_full")

    monkeypatch.setattr("freefall.capture.ocr_win.find_text_on_image", slow_ocr)

    async def run():
        task = asyncio.create_task(controller.run_screen_task("点击确定", live=True, killswitch=switch))
        while not started.is_set():
            await asyncio.sleep(0.005)
        t0 = time.perf_counter()
        switch.trigger("esc-x2")
        res = await task
        return res, time.perf_counter() - t0

    res, abort_latency = asyncio.run(run())
    release.set()
    assert not res.ok and "急停" in (res.error or "")
    assert abort_latency < 0.08
    mouse.post.assert_not_called()


def test_win_app_metrics_badge_formatting():
    from freefall.agents.controller import AgentResult
    from freefall.voice_win import VoiceMetrics
    from freefall.win_app import FreefallWindowsApp

    vm = VoiceMetrics(cold_start_ms=0.2, speech_ms=420.0, tail_wait_ms=200.0, asr_ms=36.0, total_ms=656.0, early_stopped=True, threads=12)
    res_ocr = AgentResult(target="screen", ok=True, duration_sec=0.26, meta={"ocr": True, "ocr_ms": 212.0, "click_ms": 48.0, "tier": "winrt_full", "cache_hit": False})
    badge_ocr = FreefallWindowsApp._format_metrics_badge(vm, res_ocr)
    assert "ASR 36" in badge_ocr and "OCR 212·WinRT" in badge_ocr and "Early" in badge_ocr

    res_cache = AgentResult(target="screen", ok=True, duration_sec=0.055, meta={"ocr": True, "ocr_ms": 4.2, "click_ms": 48.0, "tier": "winrt_full", "cache_hit": True})
    badge_cache = FreefallWindowsApp._format_metrics_badge(vm, res_cache)
    assert "Cache" in badge_cache

