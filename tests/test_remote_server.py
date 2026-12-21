import json
import logging
import queue
import threading
import time
from contextlib import ExitStack
from dataclasses import replace

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from freefall.remote import RemoteConfig, RemoteServer, RemoteStateSnapshot


class Bridge:
    def __init__(self):
        self.snapshot = RemoteStateSnapshot("idle", False, False, "ready", "", False, "loopback", 1)
        self.calls = []

    def get_snapshot(self):
        return self.snapshot

    def submit_command(self, text, source):
        if self.snapshot.estop_latched:
            return False, "estop_latched"
        if self.snapshot.paused:
            return False, "paused"
        self.snapshot = replace(self.snapshot, last_command="queued")
        return True, "ok"

    def request_pause(self, source):
        self.snapshot = replace(self.snapshot, paused=True)
        return True, "ok"

    def request_resume(self, source):
        assert not self.snapshot.estop_latched
        self.snapshot = replace(self.snapshot, paused=False)
        return True, "ok"

    def trigger_estop(self, source):
        self.calls.append(source)
        self.snapshot = replace(self.snapshot, estop_latched=True)
        return self.snapshot


@pytest.fixture
def ui_queue():
    return queue.Queue()


@pytest.fixture
def server(ui_queue):
    instance = RemoteServer(RemoteConfig(port=0), Bridge(), ui_queue=ui_queue)
    assert instance.start() == instance.bound_origin
    assert instance._thread.daemon
    try:
        yield instance
    finally:
        instance.stop()
        assert not instance._thread.is_alive()


def channel(server, path="/ws", **kwargs):
    kwargs.setdefault("origin", server.bound_origin)
    return connect(server.bound_origin.replace("http:", "ws:") + path, proxy=None,
                   open_timeout=2, close_timeout=1, **kwargs)


def send(ws, op, **kwargs):
    ws.send(json.dumps(dict(op=op, **kwargs)))
    return json.loads(ws.recv(timeout=2))


def pair(server, ws):
    code, _ = server.auth.issue_pairing_code()
    result = send(ws, "pair", code=code, req_id="r1")
    assert result["ok"] and result["req_id"] == "r1"
    return result["data"]


def test_notify_only_authenticated_sessions(server, ui_queue):
    with httpx.Client(trust_env=False) as client:
        assert client.get(server.bound_origin + "/").status_code == 200
    with channel(server) as ws:
        assert not send(ws, "auth", token="invalid")["ok"]
    with channel(server) as ws:
        assert ui_queue.empty()
        data = pair(server, ws)
        assert ui_queue.get_nowait() == ("remote_authenticated", server)
        assert send(ws, "ping")["ok"]
    with channel(server) as ws:
        assert send(ws, "auth", token=data["token"])["ok"]
        assert ui_queue.get_nowait() == ("remote_authenticated", server)
    with channel(server, "/ws/stop") as ws:
        assert send(ws, "stop", token=data["stop_token"])["ok"]
        assert server.bridge.snapshot.estop_latched
    assert ui_queue.empty()


def test_http(server):
    with httpx.Client(base_url=server.bound_origin, trust_env=False) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert "未加密局域网连接：严禁用于公共 Wi-Fi" in response.text
        for bad in ["http://", "https://", "#token=", "localStorage", "sessionStorage",
                    "document.cookie", "console.log"]:
            assert bad not in response.text
        assert client.get("/healthz").json() == {"ok": True, "protocol": "1"}


@pytest.mark.parametrize("path", ["/ws", "/ws/stop"])
@pytest.mark.parametrize("origin", [None, "https://evil.example"])
def test_origin(server, path, origin):
    with pytest.raises(InvalidStatus) as exc:
        channel(server, path, origin=origin)
    assert exc.value.response.status_code == 403


@pytest.mark.parametrize("mode,host,allowed", [
    ("lan_insecure", "::ffff:192.168.1.5", True),
    ("lan_tls", "8.8.8.8", False),
    ("lan_tls", "100.64.0.1", False),
    ("lan_tls", "::1", False),
    ("lan_tls", "127.0.0.2", False),
    ("tailscale_tls", "100.64.0.1", True),
    ("tailscale_insecure", "192.168.1.5", False),
    ("tailscale_tls", "127.0.0.1", True),
    ("loopback", "192.168.1.5", False),
])
def test_peer_policy(server, mode, host, allowed):
    server.policy = replace(server.policy, transport_mode=mode)
    headers = {"origin": server.bound_origin}
    if host == "8.8.8.8":
        headers["x-forwarded-for"] = "127.0.0.1"
    with TestClient(server._server.config.app, client=(host, 12345)) as client:
        for path in ("/", "/healthz"):
            assert client.get(path, headers=headers).status_code == (200 if allowed else 403)
        for path in ("/ws", "/ws/stop"):
            if allowed:
                with client.websocket_connect(path, headers=headers):
                    pass
            else:
                with pytest.raises(WebSocketDisconnect) as exc:
                    with client.websocket_connect(path, headers=headers):
                        pytest.fail("unexpected handshake")
                assert exc.value.code == 1008


def test_stop_connection_limit(server):
    with ExitStack() as stack:
        sockets = [stack.enter_context(channel(server, "/ws/stop")) for _ in range(8)]
        with pytest.raises(InvalidStatus) as exc:
            channel(server, "/ws/stop")
        assert exc.value.response.status_code == 403
        assert send(sockets[0], "stop")["code"] == "unauthorized"
        with pytest.raises(ConnectionClosed):
            sockets[0].recv(timeout=1)
        with channel(server, "/ws/stop") as replacement:
            assert send(replacement, "stop")["code"] == "unauthorized"


def test_deadlines(server):
    with channel(server) as main, channel(server, "/ws/stop") as stop:
        for ws in (stop, main):
            with pytest.raises(ConnectionClosed):
                ws.recv(timeout=4)
            assert ws.close_code == 1008 and ws.close_reason == "auth_timeout"


def test_commands(server):
    with channel(server) as ws:
        data = pair(server, ws)
        assert send(ws, "ping")["ok"]
        assert send(ws, "status")["data"]["snapshot"] == data["snapshot"]
        assert send(ws, "pause")["data"]["snapshot"]["paused"]
        assert not send(ws, "resume")["data"]["snapshot"]["paused"]
        assert send(ws, "command", text="hello")["ok"]
        for op in ("text", "unknown"):
            assert send(ws, op, text="hello")["code"] == "unsupported"
        for token in (None, "wrong", data["token"]):
            with channel(server, "/ws/stop") as stop:
                assert send(stop, "stop", token=token)["code"] == "unauthorized"
        assert not server.bridge.calls
        with channel(server, "/ws/stop") as stop:
            assert send(stop, "stop", token=data["stop_token"])["data"]["estop_latched"]
        assert server.bridge.calls == ["remote_ws_stop"]
        assert send(ws, "resume")["code"] == "estop_latched"
    with channel(server) as ws:
        assert not send(ws, "auth", token=data["stop_token"])["ok"]
    with channel(server) as ws:
        assert send(ws, "auth", token=data["token"])["ok"]
        server.auth.revoke_all()
        assert send(ws, "pause")["code"] == "unauthorized"


def test_stop_bypasses_blocked_control(server):
    entered, release = threading.Event(), threading.Event()

    def pause(source):
        entered.set()
        release.wait(4)
        return True, "ok"

    server.bridge.request_pause = pause
    with channel(server) as ws:
        data = pair(server, ws)
        ws.send('{"op":"pause"}')
        try:
            assert entered.wait(1)
            with channel(server, "/ws/stop") as stop:
                assert send(stop, "stop", token=data["stop_token"])["ok"]
        finally:
            release.set()


@pytest.mark.parametrize("path,limit", [("/ws", 4096), ("/ws/stop", 1024)])
def test_limit(server, path, limit):
    with channel(server, path) as ws:
        ws.send('{"op":"stop"}'.ljust(limit+1))
        with pytest.raises(ConnectionClosed):
            ws.recv(timeout=2)
        assert ws.close_code == 1009
    assert not server.bridge.calls


def test_shutdown(server):
    with channel(server) as ws:
        data = pair(server, ws)
        start = time.monotonic()
        server.stop(timeout_s=1.5)
        assert time.monotonic() - start < 1.5
        assert not server._thread.is_alive()
        assert not server.auth.verify_stop_token(data["stop_token"])
        with pytest.raises(ConnectionClosed):
            ws.recv(timeout=1)
        assert ws.close_code == 1001


def test_rate_limit(server):
    with channel(server) as ws:
        pair(server, ws)
        for _ in range(20):
            assert send(ws, "ping")["ok"]
        assert send(ws, "pause")["code"] == "rate_limited"


def test_shutdown_with_stalled_bridge(server):
    entered, release = threading.Event(), threading.Event()

    def stalled():
        entered.set()
        release.wait(5)
        return server.bridge.snapshot

    with channel(server) as ws:
        pair(server, ws)
        server.bridge.get_snapshot = stalled
        ws.send('{"op":"status"}')
        try:
            assert entered.wait(1)
            start = time.monotonic()
            server.stop()
            assert time.monotonic() - start < 1.5
            assert not server._thread.is_alive()
            assert server._worker.thread.daemon
        finally:
            release.set()
            server._worker.thread.join(1)
        assert not server._worker.thread.is_alive()


def test_host_logging_untouched():
    logger = logging.getLogger("uvicorn.access")
    handler = logging.NullHandler()
    logger.addHandler(handler)
    server = RemoteServer(RemoteConfig(port=0), Bridge())
    try:
        server.start()
        assert handler in logger.handlers
        assert not server._server.config.proxy_headers
    finally:
        server.stop()
        logger.removeHandler(handler)


def test_unauthenticated_and_invalid_frames(server):
    with channel(server) as ws:
        assert send(ws, "stop")["code"] == "unauthorized"
    with channel(server) as ws:
        assert send(ws, "command")["code"] == "unauthorized"
    with channel(server, "/ws/stop") as ws:
        ws.send(b"not json")
        assert json.loads(ws.recv(timeout=1))["code"] == "bad_frame"
    assert not server.bridge.calls


def test_pair_lockout(server):
    server.auth.issue_pairing_code()
    for i in range(5):
        with channel(server) as ws:
            assert send(ws, "pair", code="wrong")["code"] == (
                "rate_limited" if i == 4 else "invalid_code")


def test_command_contract(server):
    with channel(server) as ws:
        data = pair(server, ws)
        with channel(server, "/ws/stop") as stop:
            assert send(stop, "command", text="go", token=data["stop_token"])["code"] == "unsupported"
        for text in ("", None, "x"*121, "hello\n", "a\x7f"):
            result = send(ws, "command", text=text)
            assert not result["ok"] and result["code"] == "invalid_command"
        assert send(ws, "pause")["ok"]
        assert send(ws, "command", text="go")["code"] == "paused"
        assert send(ws, "resume")["ok"]
        assert send(ws, "command", text=data["token"])["ok"]
        assert send(ws, "status")["data"]["snapshot"]["last_command"] == "queued"
        assert send(ws, "stop")["ok"]
        assert send(ws, "command", text="go")["code"] == "estop_latched"


def test_command_budget(server):
    with channel(server) as ws:
        pair(server, ws)
        for _ in range(5):
            assert send(ws, "command", text="go")["ok"]
        assert send(ws, "command", text="go")["code"] == "rate_limited"
        assert send(ws, "ping")["ok"]


def test_command_single_flight(server):
    entered, release = threading.Event(), threading.Event()
    returned = threading.Event()

    def submit(text, source):
        entered.set()
        release.wait(3)
        returned.set()
        return True, "ok"

    server.bridge.submit_command = submit
    with channel(server) as first, channel(server) as second:
        data = pair(server, first)
        assert send(second, "auth", token=data["token"])["ok"]
        first.send('{"op":"command","text":"go"}')
        try:
            assert entered.wait(1)
            assert send(second, "command", text="go")["code"] == "busy"
            with channel(server, "/ws/stop") as stop:
                assert send(stop, "stop", token=data["stop_token"])["ok"]
            assert server.bridge.snapshot.estop_latched
            assert not returned.is_set()
        finally:
            release.set()
        assert json.loads(first.recv(timeout=1))["ok"]


def test_shutdown_both_channels(server):
    with channel(server) as ws, channel(server, "/ws/stop") as stop:
        data = pair(server, ws)
        start = time.monotonic()
        server.stop()
        assert time.monotonic() - start < 2
        assert not server._thread.is_alive()
        assert not server.auth.verify_session_token(data["token"])
        for client in (ws, stop):
            with pytest.raises(ConnectionClosed):
                client.recv(timeout=1)
            assert client.close_code == 1001


def test_stop_cancels_desktop_worker(monkeypatch):
    from unittest.mock import Mock

    from freefall.win_app import AgentResult, FreefallWindowsApp

    app = FreefallWindowsApp.__new__(FreefallWindowsApp)
    app.running = app._closing = app._voice_listening = False
    app._voice_generation = app._guide_generation = 0
    app.killswitch = None
    app.task_queue = []
    app.ui_queue = queue.Queue()
    app.voice_engine = Mock(warm_stream=None, _stop_event=threading.Event())
    app.controller = Mock()
    app.target_var = Mock()
    app.target_var.get.return_value = "screen"
    app.guide_mode_var = Mock()
    app.guide_mode_var.get.return_value = False
    app.guide_overlay = Mock(visible=False)
    app._voice_monitor = Mock()
    app.root = app.send_btn = app._set_toast = app._append_log = Mock()
    app._clear_guide = app._cancel_rearm = Mock()
    app.codex_cwd_var = app.codex_sandbox_var = app.ds_model_var = Mock()
    app.agy_autosend_var = app.screen_live_var = Mock()
    entered, cancelled = threading.Event(), threading.Event()

    def dispatch(*args, killswitch, **kwargs):
        entered.set()
        deadline = time.monotonic() + 2
        while not killswitch.stopped and time.monotonic() < deadline:
            time.sleep(.005)
        if killswitch.stopped:
            cancelled.set()
        return AgentResult(target="screen", ok=False, channel="test", error="cancelled")

    app.controller.dispatch.side_effect = dispatch
    server = RemoteServer(RemoteConfig(port=0), app)
    server.start()
    try:
        with channel(server) as ws:
            data = pair(server, ws)
            assert send(ws, "command", text="go")["ok"]
            app._poll_queue()
            assert entered.wait(1)
            assert send(ws, "command", text="again")["code"] == "busy"
            with channel(server, "/ws/stop") as stop:
                assert send(stop, "stop", token=data["stop_token"])["ok"]
            assert cancelled.wait(.5)
            assert app.get_snapshot().last_command == "cancelled"
    finally:
        server.stop()
