"""Wave 1B user entry points, with no live audio, desktop, or model access."""
import io
import queue
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from freefall import cli, voice_win as voice, win_app, win_dialogs
from freefall.config import Config, load_config, save_user_config


def tone(hz):
    return (0.25 * np.sin(np.arange(8000) * 2 * np.pi * hz / 16000)).astype("float32")


@pytest.fixture
def doctor(monkeypatch, tmp_path):
    cfg = Config(mic_device=7)
    monkeypatch.setattr(cli, "_config_from_args", lambda args: cfg)
    monkeypatch.setattr("freefall.capture.wgc_win.wgc_capture_status", lambda: dict(backend="mock", reason="test"))
    monkeypatch.setattr("freefall.capture.ocr_win.ocr_engine_status", lambda: dict(mode="mock"))
    monkeypatch.setattr("freefall.agents.TriAgentController.status", lambda self: {
        "antigravity": dict(api_connected=False, desktop_windows=[])})
    monkeypatch.setattr(voice, "default_model_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_perm_checks", list)
    monkeypatch.setattr(cli, "_local_servers", AsyncMock(return_value=[]))
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(cli, "chatgpt_plan_check", lambda cfg: ("offline", None))
    monkeypatch.setattr(cli, "pointer_check", lambda cfg: ("off", None))
    monkeypatch.setattr("freefall.capture.displays.list_displays", list)
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (0, 0))
    monkeypatch.setattr(Config, "api_key", lambda *a: None)
    monkeypatch.setattr(Config, "api_key_source", lambda *a: None)
    monkeypatch.setattr(voice, "list_input_devices", list)
    monkeypatch.setattr(voice, "models_root_dir", lambda: tmp_path)
    return cfg


def test_doctor_without_audio(doctor, capsys, monkeypatch):
    sampler = Mock()
    monkeypatch.setattr(cli, "_sample_mic", sampler)
    assert cli.main(["doctor"]) == 0
    assert "设备:未找到麦克风 0Hz 0声道 VAD:energy_fallback (silero_vad.onnx missing)" in capsys.readouterr().out
    sampler.assert_not_called()


@pytest.mark.parametrize("backend,status", [("silero", "loaded"), ("energy_fallback", "load failed")])
def test_audio_overview_selected_device(doctor, tmp_path, monkeypatch, capsys, backend, status):
    monkeypatch.setattr(voice, "list_input_devices", lambda: [
        dict(id=0, name="Default", sample_rate=16000, channels=1, is_default=True),
        dict(id=7, name="USB 话筒", sample_rate=48000, channels=2, is_default=False),
    ])
    (tmp_path / "silero_vad.onnx").touch()
    monkeypatch.setattr(voice, "SileroVadAdapter", lambda path: SimpleNamespace(vad_backend=backend))
    assert cli.main(["doctor"]) == 0
    assert f"设备:USB 话筒 48000Hz 2声道 VAD:{backend} (silero_vad.onnx {status})" in capsys.readouterr().out
    output = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(cli.sys, "stdout", output)
    assert cli.main(["doctor"]) == 0
    assert b"Device:USB" in output.buffer.getvalue() and b"48000Hz 2ch VAD:" in output.buffer.getvalue()


@pytest.mark.parametrize("samples,code,message", [
    (tone(700) + 0.3, 0, "[OK] 收音正常，峰值 -12.0 dB"),
    (np.full(8000, 0.4), 1, "[WARN] 疑似静音或增益过低"),
    (tone(700) * 0.001, 1, "[WARN] 疑似静音或增益过低"),
    (tone(6000), 1, "[WARN] 未检出人声，请排查虚拟麦"),
    (OSError("offline"), 2, "[FAIL] 无法采样：offline"),
])
def test_mic_test_injected_in_ci(doctor, monkeypatch, capsys, samples, code, message):
    monkeypatch.setenv("CI", "true")
    sampler = Mock(side_effect=[samples])
    monkeypatch.setattr(cli, "_sample_mic", sampler)
    assert cli.main(["doctor", "--mic-test"]) == code
    sampler.assert_called_once_with(7, 16000, 0.5)
    out = capsys.readouterr().out
    assert "请对麦克风说话，采样 0.5 秒" in out and out.rstrip().endswith(message)


@pytest.mark.parametrize("variable", ["CI", "GITHUB_ACTIONS"])
def test_ci_skips_hardware(doctor, monkeypatch, capsys, variable):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv(variable, "true")
    sd = Mock()
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    assert cli.main(["doctor", "--mic-test"]) == 0
    assert "[SKIP]" in capsys.readouterr().out
    sd.InputStream.assert_not_called()


@pytest.mark.parametrize("failure", [None, "start", "read", "stop"])
def test_mic_stream_always_released(doctor, monkeypatch, failure):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    sd = Mock()
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    stream = sd.InputStream.return_value
    stream.read.return_value = (tone(440)[:, None], False)
    if failure:
        getattr(stream, failure).side_effect = OSError(failure)
    assert cli.main(["doctor", "--mic-test"]) == (2 if failure else 0)
    sd.InputStream.assert_called_once_with(device=7, samplerate=16000, channels=1, dtype="float32")
    if failure != "start":
        stream.read.assert_called_once_with(8000)
    stream.stop.assert_called_once()
    stream.close.assert_called_once()


@pytest.fixture
def panel():
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    dialog = app._settings = win_dialogs.ModelSettingsDialog.__new__(win_dialogs.ModelSettingsDialog)
    app.cfg = dialog.cfg = Config()
    app.voice_engine = dialog.voice_engine = Mock(config=Config())
    app.voice_engine.get_audio_telemetry.return_value = dict(
        active_device=0, last_switch_error=None, rms=0.04, vad_active=True, vad_backend="silero")
    app.ui_queue = queue.Queue()
    app._mic_switching = app._closing = dialog._closed = False
    app.root = Mock()
    app.guide_overlay = Mock(visible=False)
    app._voice_monitor = None
    app._set_toast = Mock()
    dialog.on_switch = app._switch_mic
    dialog.win = Mock()
    dialog.audio_stop = threading.Event()
    dialog._audio_after_id = None
    dialog.tk = dialog.ttk = Mock()
    dialog.tk.Label.side_effect = lambda *a, **kw: Mock()
    dialog.ttk.Combobox.side_effect = lambda *a, **kw: Mock()
    dialog._build_audio()
    return app, dialog


DEVICES = [dict(id=0, name="USB", hostapi="WASAPI"), dict(id=7, name="USB", hostapi="MME")]


def test_mic_options_and_empty_state(panel):
    _, dialog = panel
    dialog.set_devices([])
    dialog.mic_combo.set.assert_called_with("未找到麦克风")
    assert dialog.mic_combo.configure.call_args.kwargs["state"] == "disabled"
    dialog.set_devices(DEVICES)
    assert dialog._mic_options == [("跟随系统默认", None), ("USB (WASAPI · #0)", 0), ("USB (MME · #7)", 7)]
    dialog.mic_combo.current.assert_called_with(0)


@pytest.mark.parametrize("ok,active,error,index,message", [
    (True, 7, None, 2, "麦克风已切换"),
    (False, 0, "busy", 1, "已回退默认：busy"),
    (False, None, "busy", 0, "切换失败：busy"),
    (False, None, "permission denied", 0, "切换失败：请在系统设置中允许麦克风访问"),
    (False, None, "disconnected", 0, "切换失败：麦克风已断开，请重新连接"),
])
def test_mic_switch_returns_on_main_queue(panel, monkeypatch, ok, active, error, index, message):
    app, dialog = panel
    dialog.set_devices(DEVICES)
    dialog.mic_combo.current.return_value = 2
    saved = Mock()
    monkeypatch.setattr(win_app, "save_user_config", saved)
    threads = []

    def switch(device):
        threads.append(threading.current_thread())
        app.voice_engine.get_audio_telemetry.return_value.update(active_device=active, last_switch_error=error)
        return ok

    app.voice_engine.switch_input_device.side_effect = switch
    dialog._select_mic()
    result = app.ui_queue.get(timeout=2)
    app.voice_engine.switch_input_device.assert_called_once_with(7)
    assert threads[0] != threading.current_thread()
    saved.assert_not_called()
    app.ui_queue.put(result)
    app._poll_queue()
    assert dialog.audio_msg.configure.call_args.kwargs["text"] == message
    dialog.mic_combo.current.assert_called_with(index)
    assert not app._mic_switching
    if ok:
        saved.assert_called_once_with({"mic_device": 7})
        assert app.cfg.mic_device == 7
    else:
        saved.assert_not_called()
        assert app.cfg.mic_device is None


@pytest.mark.parametrize("how", ["close", "destroy", "quit"])
def test_meter_timer_stops_and_ignores_late_events(panel, how):
    app, dialog = panel
    dialog.win.after.return_value = "meter"
    dialog._refresh_audio()
    dialog.win.after.assert_called_once_with(80, dialog._refresh_audio)
    dialog.level_bar.configure.assert_called_with(value=pytest.approx(0.4))
    assert "检测到人声" in dialog.vad_light.configure.call_args.kwargs["text"]
    dialog.vad_status.configure.assert_called_with(text="Silero VAD 运行中")
    if how == "close":
        dialog._close()
    elif how == "destroy":
        dialog._on_destroy(SimpleNamespace(widget=dialog.win))
    else:
        app._poll_id = "poll"
        app._voice_generation = 0
        app._stop_gui_bridge = app.controller = app._cancel_rearm = Mock()
        app.continuous_voice_var = app.task_queue = app.hotkey = Mock()
        app.killswitch = None
        app._on_close()
        app.root.after_cancel.assert_called_once_with("poll")
        app.voice_engine.stop_warm_mic.assert_called_once()
    assert dialog.audio_stop.is_set() and dialog._audio_after_id is None
    dialog.win.after_cancel.assert_called_once_with("meter")
    dialog._refresh_audio()
    dialog.finish_switch(None, "late", "red")
    dialog.win.after.assert_called_once()
    dialog.audio_msg.configure.assert_not_called()


def test_idle_vad_does_not_consume_audio(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "models_root_dir", lambda: tmp_path)
    engine = voice.LocalVoiceEngine(config=Config())
    mic = engine.warm_stream = voice.WarmMicStream()
    mic.is_running = lambda: True
    mic._callback(tone(700)[:1280, None], 1280, None, None)
    stop = Mock()
    stop.wait.side_effect = [False, True]
    stop.is_set.return_value = False
    engine._monitor_idle(stop)
    assert engine.get_audio_telemetry()["vad_active"]
    np.testing.assert_array_equal(mic.read_chunk(0), tone(700)[:320])
    assert mic._pre.consumed_until == 0
    stop.is_set.return_value = True
    assert not engine.get_audio_telemetry()["vad_active"]


@pytest.mark.parametrize("claimed", [False, True])
def test_preview_releases_only_its_own_stream(monkeypatch, claimed):
    engine = voice.LocalVoiceEngine(config=Config())
    stream = Mock(active=True, device=0)
    sd = Mock()
    sd.InputStream.return_value = stream
    monkeypatch.setitem(sys.modules, "sounddevice", sd)

    def close_panel(stop):
        if claimed:
            engine.ensure_warm_mic()
        stop.set()

    monkeypatch.setattr(engine, "_monitor_idle", close_panel)
    engine.monitor_input(threading.Event())
    assert (engine.warm_stream is not None) == claimed
    assert stream.close.call_count == int(not claimed)
    engine.stop_warm_mic()
    stream.stop.assert_called_once()
    stream.close.assert_called_once()


@pytest.mark.parametrize("index,language", [(0, "zh"), (1, "auto"), (2, "en")])
def test_language_change_persists_and_rebuilds_recognizer(panel, tmp_path, monkeypatch, index, language):
    app, dialog = panel
    monkeypatch.delenv("FREEFALL_ASR_LANGUAGE", raising=False)
    path = tmp_path / "config.toml"
    monkeypatch.setattr(win_dialogs, "save_user_config", lambda values: save_user_config(values, path))
    for name in ("model.int8.onnx", "tokens.txt"):
        (tmp_path / name).touch()
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    engine = dialog.voice_engine = voice.LocalVoiceEngine(tmp_path, config=Config(asr_language="en" if index == 0 else "zh"))
    assert engine.warm_up()
    dialog.language_combo.current.return_value = index
    dialog._select_language()
    assert load_config(path).asr_language == app.cfg.asr_language == engine.config.asr_language == language
    assert dialog.audio_msg.configure.call_args.kwargs["text"] == "识别语种已切换"
    assert engine.warm_up()
    factory = sherpa.OfflineRecognizer.from_sense_voice
    assert factory.call_count == 2 and factory.call_args.kwargs["language"] == language
