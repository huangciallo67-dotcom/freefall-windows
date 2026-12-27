import asyncio
import os
import threading
import time
from types import SimpleNamespace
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
    monkeypatch.setattr("freefall._win32.inspect_foreground_window",
                        lambda: SimpleNamespace(hwnd=17, pid=os.getpid() + 1))
    monkeypatch.setattr("freefall._win32._check_pid_uipi_blocked", lambda pid: False)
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
    # Exercise the OCR baseline without starting COM against the real foreground window.
    return ctrl.TriAgentController(Config(uia_tier0_enabled=False)), mouse


@pytest.mark.parametrize("case", ["hit", "switched", "expired", "failure", "moved", "click"])
def test_prefetch_route(screen, monkeypatch, case):
    controller, mouse = screen
    from freefall.capture.backends import make_backend

    capture = make_backend("mss")
    info = SimpleNamespace(hwnd=17, pid=os.getpid() + 1)
    rect = (-1000, 200, -500, 600)
    monkeypatch.setattr("freefall._win32.inspect_foreground_window", lambda: info)
    monkeypatch.setattr(ocr, "_foreground", lambda: (info.hwnd, rect))
    winrt = Mock(wraps=ocr._run_winrt_pass)
    monkeypatch.setattr(ocr, "_run_winrt_pass", winrt)
    if case == "failure":
        winrt.side_effect = PermissionError()
    assert ocr.prefetch_active_window_ocr()
    worker = ocr._prefetch_thread
    if worker:
        worker.join(2)
        assert not worker.is_alive()
    assert winrt.call_count == 1
    winrt.side_effect = None
    if case == "switched":
        info.hwnd += 1
    elif case == "expired":
        from dataclasses import replace
        entry = ocr._prefetched
        ocr._prefetched = replace(entry, timestamp=entry.timestamp - 2.5)
    elif case == "moved":
        rect = (-900, 200, -400, 600)
    elif case == "click":
        ocr.invalidate_cache()
    result = asyncio.run(controller.run_screen_task("点击确定", live=False))
    assert result.ok and result.meta["cache_hit"] == (case == "hit")
    assert (result.meta["x"], result.meta["y"]) == (-900, 250)
    assert capture.grab.call_count == winrt.call_count == (1 if case == "hit" else 2)
    mouse.post.assert_not_called()


@pytest.mark.parametrize("ok", [True, False])
def test_live_window_action_discards_both_ocr_caches(screen, monkeypatch, ok):
    from freefall.capture.backends import make_backend

    app, _ = screen
    capture = make_backend("mss")
    monkeypatch.setattr(ocr, "_foreground", lambda: (17, (-1000, 200, -500, 600)))
    execute = Mock(return_value=SimpleNamespace(ok=ok, message="tab", blocked=False, uipi_blocked=False))
    monkeypatch.setattr("freefall._win32.execute_window_action", execute)
    winrt = Mock(wraps=ocr._run_winrt_pass)
    monkeypatch.setattr(ocr, "_run_winrt_pass", winrt)

    # Identical pixels and HWND would hit the frame cache even without prefetch.
    assert app.dispatch("screen", "点击确定").meta["x"] == -900
    assert app.dispatch("screen", "点击确定").meta["cache_hit"]
    assert ocr.prefetch_active_window_ocr()
    worker = ocr._prefetch_thread
    if worker:
        worker.join(2)
    assert ocr._prefetched is not None
    generation = ocr._OCR_CACHE.generation
    assert app.dispatch("screen", "关闭标签页").ok
    execute.assert_not_called()
    assert ocr._prefetched is not None and ocr._OCR_CACHE.generation == generation

    capture.grab.reset_mock()
    winrt.reset_mock()
    winrt.return_value = [ocr.OCRBox("确定", (270, 60, 330, 90))]
    assert app.dispatch("screen", "关闭标签页", live=True).ok is ok
    execute.assert_called_once()
    assert ocr._prefetched is None and ocr._OCR_CACHE.generation > generation
    hit = app.dispatch("screen", "点击确定")
    assert hit.ok and not hit.meta["cache_hit"] and hit.meta["x"] == -800
    assert capture.grab.call_count == winrt.call_count == 1


@pytest.mark.parametrize("action", ["escape", "live"])
def test_prefetch_busy_and_cancel_during_native_call(screen, monkeypatch, action):
    from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
    from freefall.win_app import FreefallWindowsApp
    from freefall.capture.displays import pick_display

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(ocr, "_foreground", lambda: (17, (-1000, 200, -500, 600)))
    original = ocr._run_winrt_pass

    def slow(img):
        entered.set()
        try:
            assert release.wait(3)
            return original(img)
        finally:
            finished.set()

    monkeypatch.setattr(ocr, "_run_winrt_pass", slow)
    try:
        assert ocr.prefetch_active_window_ocr() and entered.wait(1)
        worker = ocr._prefetch_thread
        assert not ocr.prefetch_active_window_ocr()
        if action == "escape":
            app = Mock(_voice_listening=True, _voice_generation=1, killswitch=KillSwitch())
            monitor = UserInputMonitor(KillSwitch(), on_kill=lambda: FreefallWindowsApp._on_voice_escape(app))
            monitor.handle("key_down", ESC_KEYCODE, False, 1.0)
            assert not app.killswitch.stopped
            monitor.handle("key_down", ESC_KEYCODE, False, 1.3)
            assert app.killswitch.stopped and app._voice_generation == 2
            app.voice_engine.stop_listening.assert_called_once()
        else:
            assert ocr.take_prefetched_match(17, pick_display(0), "确定") is None
            monkeypatch.setattr(ocr, "_run_winrt_pass", original)
            assert asyncio.run(screen[0].run_screen_task("点击确定", live=False)).ok
        worker.join(1)
        assert not worker.is_alive() and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(1)
    assert ocr._prefetched is None and ocr._ACTIVE is None


def test_prefetch_racing_readers_and_invalidation(screen, monkeypatch):
    from freefall.capture.displays import pick_display

    monkeypatch.setattr(ocr, "_foreground", lambda: (17, (-1000, 200, -500, 600)))
    barrier = threading.Barrier(9, timeout=3)
    results = []

    def consume():
        barrier.wait()
        results.append(ocr.take_prefetched_match(17, pick_display(0), "确定"))

    assert ocr.prefetch_active_window_ocr()
    worker = ocr._prefetch_thread
    if worker:
        worker.join(1)
    assert ocr._prefetched is not None
    readers = [threading.Thread(target=consume, daemon=True) for _ in range(8)]
    for thread in readers:
        thread.start()
    barrier.wait()
    ocr.invalidate_cache()
    for thread in readers:
        thread.join(1)
        assert not thread.is_alive()
    assert len(results) == 8 and sum(bool(hit) for hit in results) <= 1
    assert ocr._prefetched is None


@pytest.mark.parametrize("state", ["absent", "minimized", "uipi"])
def test_unavailable_foreground_skips_capture(screen, monkeypatch, state):
    from freefall.capture.backends import make_backend

    info = Mock(hwnd=0 if state == "absent" else 17, safe=True, uipi_blocked=state == "uipi")
    monkeypatch.setattr("freefall._win32.inspect_foreground_window", lambda: info)
    api = Mock()
    api.IsIconic.return_value = state == "minimized"
    monkeypatch.setattr("freefall._win32._window_api", lambda: api)
    assert ocr.prefetch_active_window_ocr()
    worker = ocr._prefetch_thread
    if worker:
        worker.join(1)
        assert not worker.is_alive()
    make_backend("mss").grab.assert_not_called()
    assert ocr._prefetched is None


def test_fast_click_timing_and_roi_coordinate_mapping(screen):
    controller, mouse = screen
    for _ in range(2):
        mouse.reset_mock()
        result = asyncio.run(controller.run_screen_task("点击确定", live=True))
        assert result.ok and result.meta["tier"] == "winrt_roi"
        assert result.meta["ocr_ms"] >= 0 and not result.meta["cache_hit"]
        assert 0 < result.meta["click_ms"] < 160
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

