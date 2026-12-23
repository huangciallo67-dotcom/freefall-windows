"""P0-2 / P0-3 regression tests: UI poll chain survival + OCR circuit breaker.

Pure mock: no Tk window, no native OCR, no PowerShell. The poll tests drive
``_poll_queue`` on a bare app instance; the OCR tests drive ``_bounded``
with sleepy callables so the deadline overrun path is exercised for real
without any engine.
"""
import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freefall import win_app
from freefall.capture import ocr_win as ocr


# ---------------------------------------------------------------- P0-2 poll

@pytest.fixture
def app():
    desktop = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    desktop._closing = False
    desktop.running = False
    desktop._voice_listening = False
    desktop._interim_active = False
    desktop._voice_generation = 0
    desktop._poll_id = None
    desktop._model_lock = threading.Lock()
    desktop._model_warning = None
    desktop.voice_engine = Mock(fallback_reason=None)
    desktop.ui_queue = queue.Queue()
    desktop.root = Mock()
    desktop.root.after.return_value = "poll-id"
    desktop.guide_overlay = Mock(visible=False)
    desktop._voice_monitor = None
    desktop.remote_server = None
    desktop._append_log = Mock()
    desktop._set_toast = Mock()
    desktop._model_status = Mock()
    return desktop


def test_bad_event_does_not_kill_poll_chain(app):
    # Malformed "log" payload raises on unpack inside the handler.
    app.ui_queue.put(("log", ("only-one-field",)))
    app.ui_queue.put(("log", ("hello\n", "info")))
    app._poll_queue()  # must not raise
    app.root.after.assert_called_once_with(16, app._poll_queue)
    assert app._poll_id == "poll-id"
    # The good event queued behind the bad one is consumed next tick.
    app._poll_queue()
    app._append_log.assert_called_with("hello\n", "info")
    assert app.root.after.call_count == 2


def test_poll_chain_survives_repeated_bad_events(app):
    for _ in range(3):
        app.ui_queue.put(("metrics", {"total_ms": "not-a-number"}))
        app._poll_queue()
    assert app.root.after.call_count == 3
    assert app._poll_error_streak == 3
    app._poll_queue()  # clean tick resets the streak
    assert app._poll_error_streak == 0


def test_closing_stops_poll_chain(app):
    app._closing = True
    app.ui_queue.put(("log", ("hello\n", "info")))
    app._poll_queue()
    app.root.after.assert_not_called()
    app._append_log.assert_not_called()


def test_duplicate_voice_ready_does_not_crash(app):
    # Lock never acquired: duplicate delivery used to raise
    # "release unlocked lock" and freeze the UI.
    app.ui_queue.put(("voice_ready", None))
    app.ui_queue.put(("voice_ready", None))
    app._poll_queue()
    assert app._model_status.call_count == 2
    app.root.after.assert_called_once_with(16, app._poll_queue)


def test_voice_ready_releases_held_lock_once(app):
    app._model_lock.acquire()
    app.ui_queue.put(("voice_ready", "ok"))
    app.ui_queue.put(("voice_ready", "ok"))
    app._poll_queue()
    assert not app._model_lock.locked()
    assert app._model_status.call_count == 2


def test_unknown_model_progress_stage_is_tolerated(app):
    payload = SimpleNamespace(stage="future-stage", percent=42.0, source="test")
    app.ui_queue.put(("model_progress", payload))
    app._poll_queue()
    app.root.after.assert_called_once_with(16, app._poll_queue)
    assert "42%" in app._set_toast.call_args.args[0]


# ----------------------------------------------------------------- P0-3 OCR

def _wait_zombies_drained(timeout=2.0):
    deadline = time.monotonic() + timeout
    while ocr.ocr_timeout_status()["live_zombies"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ocr.ocr_timeout_status()["live_zombies"] == 0


@pytest.fixture(autouse=True)
def ocr_isolated(monkeypatch):
    _wait_zombies_drained()
    ocr.reset_ocr_timeout_streak()
    monkeypatch.setattr(ocr.winrt_ocr_native, "reset_native_ocr", Mock())
    yield
    ocr.reset_ocr_timeout_streak()
    _wait_zombies_drained()


def _overrun():
    """One _bounded call whose worker thread outlives its deadline."""
    return ocr._bounded(lambda: time.sleep(0.3), 0.01)


def test_three_overruns_open_circuit_and_fourth_starts_no_thread():
    for _ in range(3):
        assert _overrun().status == "timeout"
    status = ocr.ocr_timeout_status()
    assert status["timeout_streak"] == 3
    assert status["ocr_disabled"] is True

    probe = Mock(return_value=ocr.OCRResult("empty"))
    started = time.monotonic()
    assert ocr._bounded(probe, 1.0).status == "timeout"
    probe.assert_not_called()  # no new zombie thread while circuit is open
    assert time.monotonic() - started < 0.2  # fails fast, no deadline wait


def test_finished_job_clears_streak():
    assert _overrun().status == "timeout"
    assert _overrun().status == "timeout"
    assert ocr.ocr_timeout_status()["timeout_streak"] == 2
    result = ocr._bounded(lambda: ocr.OCRResult("empty"), 1.0)
    assert result.status == "empty"
    assert ocr.ocr_timeout_status()["timeout_streak"] == 0
    assert ocr.ocr_timeout_status()["ocr_disabled"] is False


def test_reset_reopens_ocr_after_circuit_trips():
    for _ in range(3):
        _overrun()
    assert ocr.ocr_timeout_status()["ocr_disabled"] is True
    ocr.reset_ocr_timeout_streak()
    result = ocr._bounded(lambda: ocr.OCRResult("empty"), 1.0)
    assert result.status == "empty"


def test_cooldown_expiry_allows_probe(monkeypatch):
    for _ in range(3):
        _overrun()
    assert ocr.ocr_timeout_status()["ocr_disabled"] is True
    # Simulate the cooldown having elapsed.
    monkeypatch.setattr(ocr, "_circuit_open_until", time.monotonic() - 1)
    assert ocr.ocr_timeout_status()["ocr_disabled"] is False
    result = ocr._bounded(lambda: ocr.OCRResult("empty"), 1.0)
    assert result.status == "empty"
    assert ocr.ocr_timeout_status()["timeout_streak"] == 0


def test_live_zombie_counted_until_thread_actually_exits():
    release = threading.Event()
    try:
        assert ocr._bounded(lambda: release.wait(5), 0.01).status == "timeout"
        status = ocr.ocr_timeout_status()
        assert status["live_zombies"] == 1
        assert status["live_zombie_limit"] == ocr._LIVE_ZOMBIE_LIMIT
        # Reset clears streak/cooldown but must not fake the zombie's exit.
        ocr.reset_ocr_timeout_streak()
        status = ocr.ocr_timeout_status()
        assert status["timeout_streak"] == 0
        assert status["live_zombies"] == 1
    finally:
        release.set()
    _wait_zombies_drained()  # slot reclaimed only on real thread exit


def test_zombie_cap_fails_fast_until_slot_reclaimed(monkeypatch):
    monkeypatch.setattr(ocr, "_LIVE_ZOMBIE_LIMIT", 2)
    release = threading.Event()
    try:
        for _ in range(2):
            assert ocr._bounded(lambda: release.wait(5), 0.01).status == "timeout"
        assert ocr.ocr_timeout_status()["live_zombies"] == 2
        assert ocr.ocr_timeout_status()["ocr_disabled"] is True
        # Even with the breaker reset and cooldown gone, the cap alone
        # must fail fast without starting another thread/probe.
        ocr.reset_ocr_timeout_streak()
        probe = Mock(return_value=ocr.OCRResult("empty"))
        started = time.monotonic()
        assert ocr._bounded(probe, 1.0).status == "timeout"
        probe.assert_not_called()
        assert time.monotonic() - started < 0.2
    finally:
        release.set()
    _wait_zombies_drained()
    # Slots reclaimed: OCR works again.
    assert ocr._bounded(lambda: ocr.OCRResult("empty"), 1.0).status == "empty"


def test_cancelled_prefetch_still_counts_live_zombie():
    # cancel_prefetch wakes the owner while the native call keeps running;
    # that abandoned thread must hold a zombie slot until it truly exits,
    # without counting as a deadline overrun.
    release = threading.Event()
    started = threading.Event()

    def blocked():
        started.set()
        release.wait(5)
        return ocr.OCRResult("empty")

    outcome = []
    owner = threading.Thread(
        target=lambda: outcome.append(
            ocr._bounded(blocked, 5.0, prefetch_epoch=ocr._prefetch_epoch)),
        daemon=True)
    try:
        owner.start()
        assert started.wait(2.0)
        ocr.cancel_prefetch()
        owner.join(2.0)
        assert not owner.is_alive()
        assert outcome[0].status == "timeout"
        status = ocr.ocr_timeout_status()
        assert status["live_zombies"] == 1
        assert status["timeout_streak"] == 0
    finally:
        release.set()
    _wait_zombies_drained()


def test_finished_and_failed_jobs_take_no_zombie_slot():
    assert ocr._bounded(lambda: ocr.OCRResult("empty"), 1.0).status == "empty"
    with pytest.raises(ValueError):
        ocr._bounded(Mock(side_effect=ValueError("boom")), 1.0)
    assert ocr.ocr_timeout_status()["live_zombies"] == 0


def test_close_reaps_process_after_kill():
    worker = ocr._WindowsOCRWorker()
    proc = Mock()
    proc.poll.return_value = None
    proc.wait.side_effect = [TimeoutError("still alive"), None]
    worker._proc = proc
    worker.close()
    proc.terminate.assert_called_once_with()
    proc.kill.assert_called_once_with()
    assert proc.wait.call_count == 2  # terminate wait + post-kill reap
    assert worker._proc is None
