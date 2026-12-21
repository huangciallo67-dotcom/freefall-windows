import asyncio
import contextlib
import ipaddress
import logging
import queue
import socket
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from typing import Protocol

import uvicorn
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect
from uvicorn.middleware.message_logger import MessageLoggerMiddleware
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from .auth import AuthManager
from .network import classify_bind_host, validate_bind_policy
from .protocol import (ALLOWED_OPS, MAX_STOP_FRAME_BYTES, MAX_WS_FRAME_BYTES,
                       PROTOCOL_VERSION, RemoteStateSnapshot, make_ack, parse_client_frame,
                       valid_command)
from .ui_assets import build_remote_ui_html


@dataclass(frozen=True)
class RemoteConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    cert_path: str = ""
    key_path: str = ""
    allow_insecure_lan: bool = False


class RemoteBridge(Protocol):
    def submit_command(self, text: str, source: str = "remote_ws") -> tuple[bool, str]: ...
    def get_snapshot(self) -> RemoteStateSnapshot: ...
    def request_pause(self, source: str) -> tuple[bool, str]: ...

    def request_resume(self, source: str) -> tuple[bool, str]:
        """Atomically reject a latched stop with (False, 'estop_latched')."""
        ...

    def trigger_estop(self, source: str) -> RemoteStateSnapshot:
        """Latch immediately without waiting for UI, audio or control work."""
        ...


class _Server(uvicorn.Server):
    install_signal_handlers = lambda self: None
    capture_signals = contextlib.nullcontext

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            self.ready.set()


class _Config(uvicorn.Config):
    def configure_logging(self):
        # Uvicorn's default access_log=False removes the host's handlers.
        pass

    def load(self):
        super().load()
        if isinstance(self.loaded_app, MessageLoggerMiddleware):
            self.loaded_app = self.loaded_app.app


class _LocalHTTP(H11Protocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.access_log = False
        self.logger = logging.Logger("remote.http", logging.CRITICAL + 1)


class _SocketProtocol(WebSocketsSansIOProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Keep request URLs, headers and frame contents out of host logging.
        self.logger = self.conn.logger = logging.Logger("remote.ws", logging.CRITICAL + 1)
        self.conn.debug = False

    def handle_connect(self, event):
        if event.path != "/ws":
            self.conn.max_size = MAX_STOP_FRAME_BYTES
        super().handle_connect(event)


class _BridgeWorker:
    """Serialize ordinary calls. A stalled desktop must not hold up interpreter exit."""

    def __init__(self, loop):
        self.loop = loop
        self.jobs = queue.SimpleQueue()
        self.lock = asyncio.Lock()
        self.thread = threading.Thread(target=self._work, name="RemoteBridge", daemon=True)
        self.thread.start()

    def _work(self):
        while (job := self.jobs.get()) is not None:
            future, func, args = job
            if future.cancelled():
                continue
            try:
                value = func(*args)
                setter = future.set_result
            except Exception:
                value = RuntimeError("bridge unavailable")
                setter = future.set_exception
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self._finish, future, setter, value)

    @staticmethod
    def _finish(future, setter, value):
        if not future.done():
            setter(value)

    async def call(self, func, *args):
        async with self.lock:
            future = self.loop.create_future()
            self.jobs.put((future, func, args))
            return await future

    def close(self):
        self.jobs.put(None)


_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "script-src 'unsafe-inline'; connect-src 'self' ws: wss:",
}


class RemoteServer:
    def __init__(self, config: RemoteConfig, bridge: RemoteBridge, auth: AuthManager | None = None,
                 *, max_stop_connections: int = 8, ui_queue: queue.Queue | None = None):
        self.config = config
        self._ui_queue = ui_queue
        self.bridge = bridge
        self.auth = auth if auth is not None else AuthManager()
        self.bound_origin = ""
        self._thread = self._loop = self._server = None
        self._active = {}
        self.max_stop_connections = max_stop_connections
        self._stop_connections = 0
        self._closing = threading.Event()

    def start(self, timeout_s: float = 3.0) -> str:
        if self._thread and self._thread.is_alive():
            raise RuntimeError("already running")
        cfg = self.config
        policy = validate_bind_policy(**asdict(cfg))
        sock = socket.socket(socket.AF_INET6 if ":" in policy.host else socket.AF_INET)
        try:
            sock.bind((policy.host, policy.port))
            self.policy = replace(policy, port=sock.getsockname()[1])
            self.bound_origin = self.policy.origin
            self._html = build_remote_ui_html(
                tls_enabled=policy.tls_enabled, transport_mode=policy.transport_mode,
                is_derp_relayed=policy.is_derp_relayed)
            app = Starlette(routes=[
                Route("/", self._home), Route("/healthz", self._health),
                WebSocketRoute("/ws", self._ws), WebSocketRoute("/ws/stop", self._ws),
            ])
            self._server = _Server(_Config(
                app, host=policy.host, port=self.policy.port, log_config=None,
                access_log=False, proxy_headers=False, lifespan="off", ws=_SocketProtocol,
                http=_LocalHTTP,
                ws_max_size=MAX_WS_FRAME_BYTES, ws_per_message_deflate=False,
                ssl_certfile=cfg.cert_path or None, ssl_keyfile=cfg.key_path or None,
                ssl_keyfile_password="", timeout_graceful_shutdown=1.5,
            ))
            self._server.ready = threading.Event()
            self._closing.clear()
            self._thread = threading.Thread(target=self._run, args=(sock,),
                                            name="FreefallRemote", daemon=True)
            self._thread.start()
        except BaseException:
            sock.close()
            self.bound_origin = ""
            raise
        if not self._server.ready.wait(timeout_s) or not self._server.started:
            self.stop()
            raise RuntimeError("remote server failed to start")
        return self.bound_origin

    def _run(self, sock):
        loop = self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._worker = _BridgeWorker(loop)
        self._commands = deque()
        try:
            loop.run_until_complete(self._server.serve(sockets=[sock]))
        except (Exception, SystemExit):
            logging.getLogger(__name__).error("Remote server failed")
        finally:
            self._closing.set()
            self.auth.revoke_all()
            self._worker.close()
            sock.close()
            for task in asyncio.all_tasks(loop):
                task.cancel()
            loop.run_until_complete(asyncio.sleep(0))
            loop.close()
            self._active.clear()
            self._server.ready.set()

    async def _shutdown(self):
        try:
            active = self._active.copy()
            await asyncio.gather(*(ws.close(1001) for ws in active), return_exceptions=True)
            # A handler waiting on the desktop won't read the disconnect.
            for task in active.values():
                task.cancel()
        finally:
            self._server.should_exit = True

    def stop(self, timeout_s: float = 1.5) -> None:
        deadline = time.monotonic() + timeout_s
        self._closing.set()
        self.auth.revoke_all()
        if self._thread and self._thread.is_alive():
            if self._loop and self._loop.is_running():
                with contextlib.suppress(RuntimeError):
                    self._loop.call_soon_threadsafe(lambda: asyncio.create_task(self._shutdown()))
            else:
                self._server.should_exit = True
            if threading.current_thread() is not self._thread:
                self._thread.join(max(0, deadline - time.monotonic() - .01))
            if self._thread.is_alive():
                self._server.should_exit = True
                logging.getLogger(__name__).warning("Remote shutdown pending")
        self.bound_origin = ""

    def _peer_allowed(self, client):
        if client is None:
            return False
        try:
            ip = ipaddress.ip_address(client.host)
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address):
            ip = ip.ipv4_mapped
            if ip is None:
                return False
        if str(ip) == "127.0.0.1":
            return True
        mode = self.policy.transport_mode.partition("_")[0]
        kind = classify_bind_host(str(ip))
        return (mode == "lan" and kind == "rfc1918") or (mode == "tailscale" and kind == "tailscale")

    async def _home(self, request):
        if not self._peer_allowed(request.client):
            return Response(status_code=403, headers=_HEADERS)
        return HTMLResponse(self._html, headers=_HEADERS)

    async def _health(self, request):
        if not self._peer_allowed(request.client):
            return Response(status_code=403, headers=_HEADERS)
        return JSONResponse({"ok": True, "protocol": PROTOCOL_VERSION}, headers=_HEADERS)

    async def _ws(self, ws):
        emergency = ws.scope["path"] == "/ws/stop"
        if (self._closing.is_set() or not self._peer_allowed(ws.client)
                or (emergency and self._stop_connections >= self.max_stop_connections)
                or ws.headers.getlist("origin") != [self.bound_origin]
                or ws.scope["query_string"]):
            await ws.close(1008)
            return
        self._active[ws] = asyncio.current_task()
        if emergency:
            self._stop_connections += 1
        try:
            await ws.accept()
            await self._session(ws, emergency)
        except (WebSocketDisconnect, OSError):
            pass
        except Exception:
            logging.getLogger(__name__).warning("Remote connection aborted")
        finally:
            self._active.pop(ws, None)
            if emergency:
                self._stop_connections -= 1
            with contextlib.suppress(RuntimeError, OSError, WebSocketDisconnect):
                await ws.close(1001 if self._closing.is_set() else 1000)

    async def _session(self, ws, emergency):
        token = None
        recent = deque()
        limit = MAX_STOP_FRAME_BYTES if emergency else MAX_WS_FRAME_BYTES
        while not self._closing.is_set():
            try:
                if token is None:
                    packet = await asyncio.wait_for(ws.receive(), 3.0 if emergency else 5.0)
                else:
                    packet = await ws.receive()
                if packet["type"] == "websocket.disconnect" or self._closing.is_set():
                    return
                frame = parse_client_frame(packet.get("text", packet.get("bytes")), max_bytes=limit)
            except TimeoutError:
                await ws.close(1008, reason="auth_timeout")
                return
            except ValueError:
                await ws.send_json(make_ack("", False, code="bad_frame"))
                return

            op = frame["op"]
            req_id = frame.get("req_id")

            async def reply(code="ok", data=None, message="", *, op=op):
                await ws.send_json(make_ack(op=op, ok=code == "ok", req_id=req_id, code=code,
                                            message=message, data=data))

            if emergency:
                if op != "stop" or frame.keys() - {"op", "token", "req_id"}:
                    await reply("unsupported")
                elif not self.auth.verify_stop_token(frame.get("token")):
                    await reply("unauthorized")
                else:
                    snap = self.bridge.trigger_estop("remote_ws_stop")
                    await reply(data={"estop_latched": snap.estop_latched})
                return

            if token is not None:
                if not self.auth.verify_session_token(token):
                    await reply("unauthorized")
                    return
                now = time.monotonic()
                while recent and recent[0] <= now - 1:
                    recent.popleft()
                if len(recent) >= 20:
                    await reply("rate_limited")
                    return
                recent.append(now)

            if op not in ALLOWED_OPS or (op != "command" and "text" in frame) or "command" in frame:
                await reply("unsupported")
                if token is None:
                    return
                continue

            data = {}
            if token is None:
                if op == "pair":
                    pair = self.auth.exchange_code(frame.get("code"), ws.client.host)
                    if not pair:
                        await reply("rate_limited" if self.auth.locked else "invalid_code")
                        return
                    token, stop = pair
                    data.update(token=token, stop_token=stop)
                elif op == "auth" and self.auth.verify_session_token(frame.get("token")):
                    token = frame["token"]
                else:
                    await reply("unauthorized")
                    return
                if self._ui_queue is not None:
                    with contextlib.suppress(queue.Full):
                        self._ui_queue.put_nowait(("remote_authenticated", self))
            elif op in {"auth", "pair"}:
                await reply("unsupported")
                continue
            elif op == "ping":
                await reply()
                continue
            elif op == "command":
                text = frame.get("text")
                if not valid_command(text):
                    await reply("invalid_command", op="command")
                    continue
                # Shared across sessions so reconnects cannot reset the budget.
                while self._commands and self._commands[0] <= now - 1:
                    self._commands.popleft()
                if self._worker.lock.locked():
                    await reply("busy", op="command")
                elif len(self._commands) >= 5:
                    await reply("rate_limited", op="command")
                else:
                    self._commands.append(now)
                    ok, code = await self._worker.call(self._command, token, text.strip())
                    await reply("ok" if ok else code, op="command")
                continue
            elif op == "stop":
                snap = self.bridge.trigger_estop("remote_ws")
                await reply(data={"estop_latched": snap.estop_latched, "snapshot": asdict(snap)})
                continue
            elif op in {"pause", "resume"}:
                ok, code = await self._worker.call(self._control, op, token)
                if not ok:
                    if code == "estop_latched":
                        await reply(code, message="Emergency stop latched; reset locally on desktop.")
                    else:
                        await reply("unauthorized")
                    continue
            data["snapshot"] = asdict(await self._worker.call(self.bridge.get_snapshot))
            await reply(data=data)

    def _command(self, token, text):
        if self._closing.is_set() or not self.auth.verify_session_token(token):
            return False, "unauthorized"
        return self.bridge.submit_command(text, "remote_ws")

    def _control(self, op, token):
        if self._closing.is_set() or not self.auth.verify_session_token(token):
            return False, "unauthorized"
        if op == "pause":
            return self.bridge.request_pause("remote_ws")
        if self.bridge.get_snapshot().estop_latched:
            return False, "estop_latched"
        return self.bridge.request_resume("remote_ws")
