"""Windows remote wiring with mocked Tk and audio, and loopback-only networking."""
import json
import queue
import socket
import subprocess
import threading
import time
from unittest.mock import Mock

import pytest

from freefall import cli, win_app
from freefall.config import Config, ConfigError, save_user_config
from freefall.remote import RemoteServer
from freefall.safety.killswitch import KillSwitch


def test_remote_config_is_mode_only():
    assert Config().remote_mode == Config(remote_mode="invalid").remote_mode == "off"
    path = Mock()
    path.read_text.return_value = 'remote_mode = "lan"'
    assert Config(remote_mode="lan").public_dict()["remote_mode"] == "lan"
    for key in ("allow_insecure_lan", "remote_allow_insecure_lan", "pairing_code",
                "token", "session_token", "stop_token", "remote_key", "remote_bind"):
        assert key not in Config().public_dict()
        with pytest.raises(ConfigError):
            save_user_config({key: "secret"}, path)
    path.parent.mkdir.assert_not_called()


def test_win_remote_options(monkeypatch):
    parser = cli.build_parser()
    defaults = parser.parse_args(["win"])
    assert defaults.remote is None and not defaults.remote_allow_insecure_lan
    launch = Mock(return_value=0)
    monkeypatch.setattr(win_app, "main", launch)
    args = parser.parse_args(["win", "--remote", "tailscale", "--remote-bind", "100.64.1.5",
                              "--remote-cert", "cert", "--remote-key", "key",
                              "--remote-allow-insecure-lan"])
    assert args.func(args) == 0
    launch.assert_called_once_with(workspace=None, guide=False, remote="tailscale",
                                   remote_bind="100.64.1.5", remote_cert="cert",
                                   remote_key="key", remote_allow_insecure_lan=True)
    with pytest.raises(SystemExit):
        parser.parse_args(["win", "--remote", "public"])


@pytest.mark.parametrize("available", [True, False])
def test_doctor_remote_never_binds(monkeypatch, capsys, available):
    def forbidden(*args, **kwargs):
        pytest.fail("doctor tried to open a port")

    monkeypatch.setattr(socket.socket, "bind", forbidden)
    monkeypatch.setattr(socket.socket, "listen", forbidden)
    monkeypatch.setattr(RemoteServer, "start", forbidden)
    run = Mock()
    run.return_value.stdout = b'{"BackendState":"Running"}'
    if not available:
        run.side_effect = FileNotFoundError()
    monkeypatch.setattr(subprocess, "run", run)
    cli._remote_overview(Config(remote_mode="lan"))
    out = capsys.readouterr().out
    assert "Remote: lan" in out
    assert ("running" if available else "unavailable") in out
    assert run.call_args.kwargs["shell"] is False and run.call_args.kwargs["timeout"] <= 1


@pytest.fixture
def app():
    desktop = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    desktop._closing = desktop.running = desktop._voice_listening = False
    desktop._voice_generation = 0
    desktop.ui_queue = queue.Queue()
    desktop.killswitch = KillSwitch()
    desktop._bridge_killswitch = KillSwitch()
    desktop.controller = Mock()
    desktop.root = Mock()
    desktop.voice_engine = Mock(warm_stream=None, _stop_event=threading.Event())
    desktop.reset_btn = Mock()
    desktop._set_toast = Mock()
    desktop._start_task = Mock()
    return desktop


def test_stop_latches_without_tk_or_audio(app):
    assert app.request_pause("ws") == (True, "ok")
    assert app.get_snapshot().paused
    assert app.request_resume("ws") == (True, "ok")
    app.voice_engine._stop_event.clear()
    assert app.trigger_estop("remote_ws_stop").estop_latched
    assert app.killswitch.stopped and app._bridge_killswitch.stopped
    app.controller.cancel_session.assert_called_once()
    assert app.voice_engine._stop_event.is_set()
    assert not app.root.mock_calls and not app.voice_engine.mock_calls
    assert app.request_resume("ws") == (False, "estop_latched")
    assert app.get_snapshot().estop_latched
    assert app.ui_queue.get_nowait()[0] == "pause_listening"
    assert app.ui_queue.get_nowait()[0] == "resume_listening"
    assert app.ui_queue.get_nowait()[0] == "voice_escape"
    app._clear_guide = app._cancel_rearm = app._clear_interim_preview = Mock()
    app.remote_btn = app.continuous_voice_var = app.mic_btn = Mock()
    app._append_log = Mock()
    app.task_queue = ["queued"]
    app._emergency_stop()
    assert not app.task_queue
    app.reset_btn.pack.assert_called_once()
    app._reset_estop()
    assert not app.get_snapshot().estop_latched
    assert app.request_resume("ws") == (True, "ok")
    app.controller.dispatch.assert_not_called()
    app._start_task.assert_not_called()


def test_voice_escape_latches_like_trigger_estop(app, monkeypatch):
    cancel = Mock()
    monkeypatch.setattr(win_app, "cancel_prefetch", cancel)
    app._clear_guide = Mock()
    hook = threading.Thread(target=app._on_voice_escape, daemon=True)
    hook.start()
    hook.join(timeout=1)
    assert not hook.is_alive()
    assert app._estop_latched and app._voice_generation == 1
    assert app.voice_engine._stop_event.is_set()
    assert app.killswitch.stopped and app._bridge_killswitch.stopped
    assert app.killswitch.reason == app._bridge_killswitch.reason == "Esc pressed twice"
    app.controller.cancel_session.assert_called_once()
    app.controller.memory.clear.assert_not_called()
    cancel.assert_not_called()
    app._clear_guide.assert_not_called()
    assert not app.root.mock_calls and not app.reset_btn.mock_calls
    assert not app.voice_engine.mock_calls
    assert app.ui_queue.get_nowait() == ("voice_escape", None)
    assert app.ui_queue.empty()
    app._start_task.assert_not_called()


def test_close_revokes_before_blocked_audio(app):
    events = []
    release = threading.Event()

    def stop_remote(timeout_s):
        assert timeout_s == 1.5
        assert not app.request_pause("ws")[0] and not app.request_resume("ws")[0]
        events.append("remote")

    def blocked():
        events.append("audio")
        release.wait(5)

    app.remote_server = Mock()
    app.remote_server.stop.side_effect = stop_remote
    app.voice_engine.stop_warm_mic.side_effect = blocked
    app._settings = app._poll_id = app._voice_monitor = None
    app._stop_gui_bridge = Mock()
    app.guide_overlay = Mock()
    app._cancel_rearm = Mock()
    app.continuous_voice_var = Mock()
    app.task_queue = []
    app.hotkey = Mock()
    app.hotkey.stop.side_effect = lambda: events.append("hotkey")
    app.root.destroy.side_effect = lambda: events.append("destroy")
    try:
        start = time.monotonic()
        app._on_close()
        assert time.monotonic() - start < 1
        assert events == ["remote", "audio", "hotkey", "destroy"]
    finally:
        release.set()


@pytest.fixture
def remote_factory(app, monkeypatch):
    from freefall import remote

    app.tk = Mock()
    app.tk.StringVar.side_effect = lambda value: Mock(get=lambda: value)
    app._remote_mode = "lan"
    app._remote_bind = "192.168.1.20"
    app._remote_tls = ("", "")
    app.remote_btn = Mock()
    app.messagebox = Mock()
    factory = Mock()
    monkeypatch.setattr(remote, "RemoteServer", factory)
    return factory


def test_remote_qr_visibility(app, monkeypatch, remote_factory):
    from freefall.remote import AuthManager
    from PIL import ImageTk

    monkeypatch.setattr(ImageTk, "PhotoImage", Mock())
    app._ensure_voice_monitor = Mock()
    app.guide_overlay = Mock(visible=False)
    app._voice_monitor = None
    area, actions = Mock(), Mock()
    app.tk.Frame.side_effect = [area, actions]
    toggle = Mock()
    app.tk.Button.side_effect = [Mock(), Mock(), Mock(), toggle]
    server = remote_factory.return_value
    server.auth = AuthManager()
    server.start.return_value = "http://192.168.1.20:8765"
    app._open_remote(auto=True, allow_insecure=True)
    area.pack.assert_called_once_with(before=toggle)
    assert toggle.configure.call_args.kwargs["text"] == "隐藏"
    toggle.configure.call_args.kwargs["command"]()
    area.pack_forget.assert_called_once()
    assert toggle.configure.call_args.kwargs["text"] == "显示二维码"
    toggle.configure.call_args.kwargs["command"]()
    assert area.pack.call_count == 2
    events = remote_factory.call_args.kwargs["ui_queue"]
    events.put_nowait(("remote_authenticated", object()))
    app._poll_queue()
    app._remote_panel.withdraw.assert_not_called()
    area.pack_forget.assert_called_once()
    events.put_nowait(("remote_authenticated", server))
    app._poll_queue()
    app._remote_panel.withdraw.assert_called_once_with()
    assert area.pack_forget.call_count == 2
    assert toggle.configure.call_args.kwargs["text"] == "显示二维码"
    actions.pack_forget.assert_not_called()
    server.stop.assert_not_called()
    assert app.trigger_estop("remote_ws_stop").estop_latched
    app._reset_estop()
    assert not app.get_snapshot().estop_latched


def test_remote_panel_close_and_reopen(app, remote_factory):
    app._open_remote()
    panel = app._remote_panel
    protocol, close = panel.protocol.call_args.args
    assert protocol == "WM_DELETE_WINDOW"
    server = app.remote_server = remote_factory.return_value
    close()
    panel.withdraw.assert_called_once_with()
    panel.destroy.assert_not_called()
    server.stop.assert_not_called()
    assert app.remote_server is server
    app._open_remote()
    assert app._remote_panel is panel
    panel.deiconify.assert_called_once_with()
    panel.lift.assert_called_once_with()
    app._stop_remote()
    close()
    panel.destroy.assert_called_once_with()
    assert app._remote_panel is None


def test_remote_panel_waits_for_ws_pairing(app):
    import httpx
    from websockets.sync.client import connect
    from freefall.remote import RemoteConfig

    app.guide_overlay = Mock(visible=False)
    app._voice_monitor = None
    panel = app._remote_panel = Mock()
    server = app.remote_server = RemoteServer(RemoteConfig(port=0), app, ui_queue=app.ui_queue)
    origin = server.start()
    try:
        assert httpx.get(origin + "/", trust_env=False).status_code == 200
        app._poll_queue()
        panel.withdraw.assert_not_called()
        with connect(origin.replace("http:", "ws:") + "/ws", origin=origin, proxy=None,
                     open_timeout=2, close_timeout=1) as ws:
            app._poll_queue()
            panel.withdraw.assert_not_called()
            code, _ = server.auth.issue_pairing_code()
            ws.send(json.dumps({"op": "pair", "code": code}))
            assert json.loads(ws.recv(timeout=2))["ok"]
            app._poll_queue()
            panel.withdraw.assert_called_once_with()
            ws.send(json.dumps({"op": "ping"}))
            assert json.loads(ws.recv(timeout=2))["ok"]
    finally:
        app._stop_remote()


def test_private_lan_requires_fresh_confirmation(app, monkeypatch, remote_factory):
    from freefall import remote
    from freefall.remote import qr_pure
    from PIL import ImageTk

    app.cfg = Config(remote_mode="off")
    app._ensure_voice_monitor = Mock()
    save = Mock()
    monkeypatch.setattr(win_app, "save_user_config", save)
    app.messagebox.askyesno.side_effect = [False, True, False]
    factory = remote_factory
    server = factory.return_value
    origin = "http://192.168.1.20:8765"
    server.start.return_value = origin
    server.policy.tls_enabled = False
    server.auth = remote.AuthManager()
    render = Mock(wraps=qr_pure.render_qr_pil)
    monkeypatch.setattr(qr_pure, "render_qr_pil", render)
    monkeypatch.setattr(ImageTk, "PhotoImage", Mock())
    app._open_remote(auto=True)
    factory.assert_not_called()
    app.messagebox.askyesno.assert_not_called()
    toggle = app.tk.Button.call_args_list[0].kwargs["command"]
    toggle()
    factory.assert_not_called()
    server.start.assert_not_called()
    toggle()
    assert factory.call_args.args[0].allow_insecure_lan
    assert app.cfg.remote_mode == "off"
    save.assert_not_called()
    assert set(vars(factory.call_args.args[1])) == {
        "get_snapshot", "request_pause", "request_resume", "trigger_estop"
    }
    render.assert_called_once_with(origin, box_size=6)
    app.killswitch = None
    assert factory.call_args.args[1].submit_command("hello") == (True, "ok")
    assert app.ui_queue.get_nowait()[0] == "remote_command"
    app.tk.Button.call_args_list[2].kwargs["command"]()
    server.stop.assert_called_once_with(timeout_s=1.5)
    toggle()
    assert app.messagebox.askyesno.call_count == 3
    factory.assert_called_once()
    server.start.assert_called_once()
    assert app.cfg.remote_mode == "off"
    save.assert_not_called()


@pytest.mark.parametrize("available,host", [(False, ""), (True, "100.64.1.6")])
def test_tailscale_rejects_unavailable_or_mismatched_ip(
        app, monkeypatch, remote_factory, available, host):
    from freefall.remote import network

    app._remote_mode = "tailscale"
    app._remote_bind = host
    probe = Mock(return_value=Mock(available=available, ipv4="100.64.1.5"))
    monkeypatch.setattr(network, "probe_tailscale", probe)
    app._open_remote(auto=True, allow_insecure=True)
    probe.assert_called_once()
    remote_factory.assert_not_called()
    app.messagebox.askyesno.assert_not_called()
    guidance = app.tk.Label.return_value.configure.call_args.kwargs["text"]
    assert "安装并登录同一 Tailscale 网络" in guidance and "清空 IP" in guidance
    assert "https://tailscale.com/download" in guidance
    assert "DERP" in guidance and "不能替代 TLS" in guidance


@pytest.mark.parametrize("tls", [("cert", ""), ("", "key")])
def test_remote_rejects_incomplete_tls(app, remote_factory, tls):
    app._remote_tls = tls
    app._open_remote(auto=True, allow_insecure=True)
    remote_factory.assert_not_called()
    assert "成对提供" in app.tk.Label.return_value.configure.call_args.kwargs["text"]


def test_command_gates(app):
    assert app.submit_command("go") == (False, "busy")
    app.killswitch = None
    for text in (" ", "x"*121, "x\r"):
        assert app.submit_command(text) == (False, "invalid_command")
    app._paused = True
    assert app.submit_command("go") == (False, "paused")
    app._closing = True
    assert app.submit_command("go") == (False, "estop_latched")


@pytest.mark.parametrize("escape", [True, False])
@pytest.mark.parametrize("queued", [True, False])
def test_remote_command_cancel(app, escape, queued):
    app.killswitch = None
    app._ensure_voice_monitor = Mock()
    app.target_var = Mock()
    app.target_var.get.return_value = "screen"
    assert app.submit_command(" token=secret ") == (True, "ok")
    assert app.get_snapshot().last_command == "queued"
    assert app.submit_command("go") == (False, "busy")
    app._start_task.assert_not_called()
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "remote_command"
    if not queued:
        app._run_remote_command(*payload)
        app._start_task.assert_called_once_with("screen", "token=secret", remote_switch=payload[1])
    if escape:
        app._on_voice_escape()
    else:
        app.trigger_estop("remote_ws_stop")
    assert payload[1].stopped
    assert app.get_snapshot().last_command == "cancelled"
    assert app.submit_command("go") == (False, "estop_latched")
    if queued:
        app._reset_estop()
        app._run_remote_command(*payload)
        app._start_task.assert_not_called()
