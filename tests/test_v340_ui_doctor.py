"""Wave 2B Windows settings and doctor, without Tk, hardware or live services."""
import hashlib
import io
import queue
import sys
import threading
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall import cli, config, model_downloader, stt_engine, voice_win, win_app, win_dialogs
from freefall.config import Config
from freefall.secrets import MemorySecretStore

KEY = "opaque-test-credential"
URL = "https://private.invalid/api"


@pytest.mark.parametrize("engine,ready,key,expected", [
    ("local_fast", False, None, "[OK] STT:local_fast model=SenseVoiceSmall status=ready"),
    ("local_accurate", True, None, "[OK] STT:local_accurate model=Paraformer-int8 status=ready"),
    ("local_accurate", False, None,
     "[WARN] STT:local_fast cfg:local_accurate status=not_downloaded fallback=local_fast"),
    ("cloud_openai", False, KEY, "[OK] STT:cloud_openai preset=custom key=set timeout=2.5s status=ready"),
    ("cloud_openai", False, None, "[WARN] STT:local_fast cfg:cloud_openai key=missing fallback=local_fast"),
    ("mock", False, None, "[OK] STT:local_fast model=SenseVoiceSmall status=ready"),
])
def test_doctor_stt(monkeypatch, tmp_path, capsys, engine, ready, key, expected):
    cfg = Mock(key_envs={}) if engine == "mock" else Config(
        stt_engine=engine, stt_cloud_provider="custom", stt_cloud_base_url=URL, stt_cloud_timeout_sec=2.5)
    cfg.api_key = Mock(return_value=key)
    cfg.api_key_source = Mock(return_value=None)
    monkeypatch.setattr(cli, "_config_from_args", lambda args: cfg)
    monkeypatch.setattr(cli, "_local_servers", AsyncMock(return_value=[]))
    for name in ("_perm_checks", "selected_key_report", "doctor_fixes", "doctor_notes", "_host_app", "_port_open"):
        monkeypatch.setattr(cli, name, Mock(return_value=[]))
    for name in ("pointer_check", "chatgpt_plan_check"):
        monkeypatch.setattr(cli, name, Mock(return_value=("offline", None)))
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr("freefall.capture.wgc_win.wgc_capture_status", lambda: dict(backend="mock", reason="test"))
    monkeypatch.setattr("freefall.capture.ocr_win.ocr_engine_status", lambda: dict(mode="mock"))
    monkeypatch.setattr("freefall.agents.TriAgentController", Mock(return_value=Mock(
        status=lambda: {"antigravity": dict(api_connected=False, desktop_windows=[])})))
    monkeypatch.setattr("freefall.capture.displays.list_displays", list)
    monkeypatch.setattr("freefall.capture.displays.cursor_position", lambda: (0, 0))
    monkeypatch.setattr(voice_win, "default_model_dir", lambda: tmp_path)
    monkeypatch.setattr(voice_win, "models_root_dir", lambda: tmp_path)
    monkeypatch.setattr(voice_win, "list_input_devices", list)
    monkeypatch.setattr(model_downloader, "find_paraformer_files", lambda: ("model", "tokens") if ready else None)
    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if "] STT:" in line]
    assert lines == [expected] and lines[0].isascii()
    assert URL not in output and KEY not in output


@pytest.mark.parametrize("valid", [True, False])
def test_paraformer_verified_install(tmp_path, monkeypatch, valid):
    monkeypatch.setenv("FREEFALL_MODEL_DIR", str(tmp_path))
    monkeypatch.delenv("FREEFALL_NO_MODEL_DOWNLOAD", raising=False)
    monkeypatch.delenv("FREEFALL_MODEL_SOURCE_URL", raising=False)
    monkeypatch.delenv("FREEFALL_MODEL_MIRROR_URL", raising=False)
    hashes = {name: hashlib.sha256(name.encode()).hexdigest() for name in model_downloader.PARAFORMER_INT8_FILES}
    monkeypatch.setattr(stt_engine, "_PARAFORMER_FILES", hashes)
    opener = Mock()
    def response(url, timeout):
        stream = io.BytesIO(url.split("/")[-1].encode() if valid else b"bad")
        stream.headers = {}
        return stream

    opener.open.side_effect = response
    assert stt_engine.ensure_paraformer_model(opener=opener) is valid
    assert bool(model_downloader.find_paraformer_files()) is valid
    assert all("sherpa-onnx-paraformer-zh" in call.args[0] for call in opener.open.call_args_list)
    if valid:
        assert stt_engine.ensure_paraformer_model(opener=opener)
        assert opener.open.call_count == 2


def widget(*args, **kwargs):
    item = Mock()
    item.options = kwargs
    item.configure.side_effect = kwargs.update
    item.get.return_value = kwargs.get("value", "")

    def set_value(value):
        item.get.return_value = value
        if "values" in kwargs:
            item.current.return_value = kwargs["values"].index(value)
        if item.trace_add.called:
            item.trace_add.call_args.args[1]()

    item.set.side_effect = set_value
    return item


@pytest.fixture
def panel(monkeypatch, tmp_path):
    path = tmp_path / "config.toml"
    store = MemorySecretStore()
    monkeypatch.setattr(config, "CONFIG_PATHS", [path])
    monkeypatch.setattr(win_dialogs, "get_default_secret_store", lambda: store)
    monkeypatch.setattr(Config, "_env_lookup", staticmethod(lambda name: (store.get(name), None)))
    for name in ("STT_ENGINE", "STT_CLOUD_PROVIDER", "STT_CLOUD_BASE_URL", "STT_CLOUD_MODEL"):
        monkeypatch.delenv("FREEFALL_" + name, raising=False)
    monkeypatch.setattr(model_downloader, "find_paraformer_files", lambda: None)
    tk = Mock()
    for name in ("Frame", "Label", "Button", "StringVar", "BooleanVar", "Entry", "Checkbutton", "Toplevel"):
        getattr(tk, name).side_effect = widget
    for name in ("Combobox", "Entry", "Notebook", "Progressbar"):
        getattr(tk.ttk, name).side_effect = widget
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    app = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    app.cfg = Config()
    app.controller = Mock()
    app._closing = False
    app._stt_switch_lock = threading.Lock()
    app._refresh_options_bar = app._refresh_status_async = app._set_toast = app._append_log = Mock()
    voice = app.voice_engine = voice_win.LocalVoiceEngine(tmp_path, config=Config())
    switched = queue.Queue()
    apply = voice.switch_stt_engine

    def switch(cfg):
        apply(cfg)
        switched.put(threading.current_thread())

    voice.switch_stt_engine = switch
    dialog = win_dialogs.ModelSettingsDialog(Mock(), app.cfg, voice_engine=voice, on_switch=Mock(),
                                             on_saved=app._on_model_config_saved,
                                             on_paraformer_ready=app._activate_paraformer)
    return dialog, switched, path, store


def select(dialog, engine):
    dialog.stt_combo.set(win_dialogs.STT_ENGINES[engine])
    dialog._select_stt()


def drain(dialog):
    result = dialog._stt_results.get(timeout=2)
    dialog._stt_results.put(result)
    dialog._drain_stt_results()


@pytest.mark.parametrize("engine", ["local_fast", "local_accurate", "cloud_openai"])
def test_save_switches_engine(panel, engine):
    dialog, switched, path, store = panel
    voice = dialog.voice_engine
    router = voice._get_stt_router()
    router.switch_engine("cloud_openai" if engine != "cloud_openai" else "local_accurate")
    old = router._engine
    old.close = Mock()
    select(dialog, engine)
    if engine == "cloud_openai":
        dialog.cloud_panel.grid.assert_called_with()
        for provider, label in win_dialogs.STT_PROVIDERS.items():
            dialog.stt_key.set("previous")
            dialog.provider_combo.set(label)
            dialog._select_stt_provider()
            assert dialog.stt_key.get() == ""
            if provider == "custom":
                dialog.custom_panel.grid.assert_called_with()
            else:
                dialog.custom_panel.grid_remove.assert_called_with()
        dialog.stt_url.set(URL)
        dialog.stt_model.set("asr")
        dialog.stt_key.set(KEY)
        assert any(call.kwargs.get("show") == "*" for call in dialog.ttk.Entry.call_args_list)
    dialog._save_all()
    assert switched.get(timeout=2) != threading.current_thread()
    old.close.assert_called_once()
    assert router.get_status()["stt_engine"] == engine
    text = path.read_text(encoding="utf-8")
    assert KEY not in text and tomllib.loads(text)["stt_engine"] == engine
    if engine == "cloud_openai":
        assert store.get("OPENAI_COMPATIBLE_API_KEY") == KEY
        assert voice.config.api_key("custom") == KEY
        assert voice.config.stt_cloud_provider == "custom"
        assert voice.config.stt_cloud_base_url == URL and voice.config.stt_cloud_model == "asr"


def test_cloud_to_cloud_uses_saved_preset(panel):
    dialog, switched, path, store = panel
    voice = dialog.voice_engine
    router = voice._get_stt_router()
    router.switch_engine("cloud_openai")
    select(dialog, "cloud_openai")
    dialog.provider_combo.set("SiliconFlow")
    dialog._select_stt_provider()
    dialog.stt_key.set(KEY)
    dialog._save_all()
    assert switched.get(timeout=2) != threading.current_thread()
    assert router._engine._config.stt_cloud_provider == "siliconflow"
    assert store.get("SILICONFLOW_API_KEY") == KEY
    assert KEY not in path.read_text(encoding="utf-8")


def test_paraformer_retry_and_activate(panel, monkeypatch):
    dialog, switched, path, _ = panel
    select(dialog, "local_accurate")
    assert "尚未下载 Paraformer 模型" in dialog.para_status.options["text"]
    threads = []

    def download():
        threads.append(threading.current_thread())
        return len(threads) == 2

    monkeypatch.setattr(stt_engine, "ensure_paraformer_model", download)
    dialog._download_paraformer()
    dialog._download_paraformer()
    assert dialog.download_btn.options["text"] == "正在下载，请稍候"
    assert dialog.download_btn.options["state"] == "disabled"
    drain(dialog)
    assert dialog.para_status.options["text"] == "下载失败，请重试"
    assert dialog.download_btn.options["state"] == "normal"
    dialog._download_paraformer()
    drain(dialog)
    assert "已就绪" in dialog.para_status.options["text"]
    assert switched.get(timeout=2) != threading.current_thread()
    assert config.load_config(path).stt_engine == "local_accurate"
    assert len(threads) == 2 and threading.current_thread() not in threads


@pytest.mark.parametrize("finish", ["success", "stale", "closed"])
@pytest.mark.parametrize("kind", ["probe", "download"])
def test_async_results(panel, monkeypatch, kind, finish):
    dialog, switched, path, _ = panel
    threads = []

    def probe(cfg, *, api_key):
        threads.append((threading.current_thread(), cfg.stt_cloud_provider, api_key))
        return False, "已限流或额度不足"

    monkeypatch.setattr(stt_engine, "test_cloud_stt_connection", probe)
    monkeypatch.setattr(stt_engine, "ensure_paraformer_model", lambda: True)
    if kind == "probe":
        select(dialog, "cloud_openai")
        dialog.stt_key.set(KEY)
        dialog._test_stt()
        assert dialog.probe_btn.options["text"] == "正在测试连接"
        if finish == "stale":
            dialog.stt_key.set("different")
    else:
        select(dialog, "local_accurate")
        dialog._download_paraformer()
        if finish == "stale":
            select(dialog, "local_fast")
    if finish == "closed":
        dialog._on_destroy(SimpleNamespace(widget=dialog.win))
        dialog.download_btn.configure.reset_mock()
        dialog.probe_btn.configure.reset_mock()
    drain(dialog)
    if finish == "closed":
        dialog.download_btn.configure.assert_not_called()
        dialog.probe_btn.configure.assert_not_called()
    if kind == "probe":
        assert threads[0][0] != threading.current_thread() and threads[0][1:] == ("groq", KEY)
        if finish != "closed":
            assert dialog.probe_btn.options["text"] == "测试连接"
        assert dialog.probe_status.options["text"] == ("已限流或额度不足" if finish == "success" else "")
    if finish != "success" or kind == "probe":
        assert not path.exists() and switched.empty()
