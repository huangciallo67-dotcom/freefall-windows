import hashlib
import os
import queue
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from freefall import model_downloader as dl, voice_win, win_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    a = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    a.root = Mock()
    a.guide_overlay = SimpleNamespace(visible=False)
    a._voice_monitor = None
    a.ui_queue = queue.Queue()
    a._closing = a._voice_listening = a.running = False
    a._model_lock = threading.Lock()
    a._model_warning = None
    a._fallback_notified = False
    a._tray = Mock()
    a._append_log = Mock()
    a.brand = Mock()
    a.toast_label = Mock()
    a._last_toast_state = ("", "")
    a.voice_engine = voice_win.LocalVoiceEngine(tmp_path, config=SimpleNamespace(asr_language="zh"))
    a.voice_engine.ensure_warm_mic = Mock()
    monkeypatch.setattr(dl, "sensevoice_model_dir", lambda: tmp_path / "models")
    monkeypatch.setattr(dl, "legacy_sensevoice_model_dir", lambda: tmp_path / "legacy")
    monkeypatch.setattr(dl.urllib.request, "build_opener", Mock(side_effect=AssertionError("offline")))
    return a


def finish(app):
    deadline = time.monotonic() + 5
    while app._model_lock.locked():
        assert time.monotonic() < deadline
        app._poll_queue()
        time.sleep(0.005)


def test_warning_and_manual_recovery(app, monkeypatch):
    directory = dl.sensevoice_model_dir()
    failed = dl.ModelEnsureResult(False, directory, error="SHA256 mismatch")
    ensure = dl.ensure_sensevoice_model
    monkeypatch.setattr(dl, "ensure_sensevoice_model", Mock(return_value=failed))
    monkeypatch.setattr(voice_win, "sys", SimpleNamespace(platform="win32"))
    app._prepare_model(startup=True)
    finish(app)
    engine = app.voice_engine
    assert engine.backend_name() == "windows-sapi"
    assert engine.fallback_reason == failed.error
    assert app.brand.configure.call_args.kwargs["fg"] == win_app.WARN
    assert "备用语音精度较低" in app._last_toast_state[0]
    assert "右键" in app._tray.update.call_args.args[1]
    app._prepare_model()
    finish(app)
    assert app._tray.update.call_args.args[1] == ""
    assert failed.error in app._last_toast_state[0]

    directory.mkdir()
    hashes = {}
    for name in dl.SENSEVOICE_FILES:
        data = name.encode()
        (directory / name).write_bytes(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(dl, "ensure_sensevoice_model",
                        lambda **kw: ensure(expected_hashes=hashes, **kw))
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    app._prepare_model()
    finish(app)
    assert engine.backend_name() == "sensevoice-local"
    assert engine._get_recognizer() is sherpa.OfflineRecognizer.from_sense_voice.return_value
    assert engine.fallback_reason is app._model_warning is None
    assert app._last_toast_state == ("本地语音模型已就绪", win_app.OK)
    app.brand.configure.assert_called_with(text="✦ Freefall", fg=win_app.ACCENT)
    dl.urllib.request.build_opener.assert_not_called()


def test_only_one_download(app, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    workers = []

    def download(**kwargs):
        workers.append(threading.current_thread())
        entered.set()
        release.wait(5)
        return dl.ModelEnsureResult(False, dl.sensevoice_model_dir(), error="offline")

    monkeypatch.setattr(dl, "ensure_sensevoice_model", download)
    app._prepare_model()
    try:
        assert entered.wait(2)
        app._poll_queue()
        assert "正在下载" in app._last_toast_state[0]
        calls = [threading.Thread(target=app._prepare_model) for _ in range(8)]
        for thread in calls:
            thread.start()
        for thread in calls:
            thread.join()
        assert len(workers) == 1 and workers[0] != threading.current_thread()
    finally:
        release.set()
    finish(app)


def test_open_model_directory(app, monkeypatch):
    directory = dl.sensevoice_model_dir()
    assert not directory.exists()
    opened = Mock(side_effect=lambda path: directory.is_dir() or pytest.fail("missing directory"))
    monkeypatch.setattr(os, "startfile", opened, raising=False)
    app._open_model_dir()
    opened.assert_called_once_with(str(directory))
