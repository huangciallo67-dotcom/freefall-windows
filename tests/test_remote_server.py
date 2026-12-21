import json
import logging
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
def server():
    instance = RemoteServer(RemoteConfig(port=0), Bridge())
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
        for op in ("command", "text", "unknown"):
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
        assert send(ws, "command")["code"] == "unsupported"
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
