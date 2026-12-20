"""Freefall MCP tools. The app is the only live input backend."""

import asyncio
import hmac
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ImageContent, TextContent
from starlette.responses import Response
from pydantic import BaseModel, Field

from ..config import load_config
from ..server import Session, socket_path

from .windows_backend import WindowsMcpBackend

Mode = Literal["dry-run", "background", "drive", "guide", "live"]
LEGACY = {"observe", "run_task", "task_status", "tasks", "act", "point", "decide", "stop", "set_mode"}


class LocalHTTP(FastMCP):
    def streamable_http_app(self):
        token = os.environ.get("FREEFALL_MCP_TOKEN", "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Set FREEFALL_MCP_TOKEN to a random token (32+ printable ASCII characters, no spaces)")
        expected = ("Bearer " + token).encode()
        app = super().streamable_http_app()

        def authenticate(next_app):
            async def handle(scope, receive, send):
                if scope["type"] == "http":
                    values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
                    if len(values) != 1 or not hmac.compare_digest(values[0], expected):
                        return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                await next_app(scope, receive, send)
            return handle

        app.add_middleware(authenticate)
        return app


class Decision(BaseModel):
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None
    levels: int | None = Field(None, ge=2, le=10)


class Bridge:
    def __init__(self, *, mode: str | None = None, allow_live: bool | None = None):
        self.mode, self.allow_live = mode, allow_live
        self.windows_backend = None
        self.local = None

    async def close(self):
        if self.windows_backend:
            await self.windows_backend.close()
        if self.local:
            await self.local.close()
            self.local = None

    @staticmethod
    async def _open_windows(path):
        """(reader, writer, token) for the brain's loopback control port, or
        None when no brain is running (missing, stale or malformed endpoint)."""
        try:
            endpoint = json.loads(Path(path).read_text(encoding="utf-8"))
            port, token = int(endpoint["port"]), endpoint["token"]
            if not isinstance(token, str):
                return None
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, limit=16 << 20), 5
            )
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            return None
        return reader, writer, token

    async def call(self, op, **args):
        path = socket_path(int(os.getenv("FREEFALL_PORT", "8765")))
        conn = None
        if op not in LEGACY:
            conn = None
        elif sys.platform == "win32":
            conn = await self._open_windows(path)
        else:
            try:
                reader, writer = await asyncio.open_unix_connection(path, limit=16 << 20)
                conn = reader, writer, None
            except (FileNotFoundError, ConnectionRefusedError):
                pass
        if conn is not None:
            reader, writer, token = conn
            request = dict(op=op, **args)
            if token is not None:
                request["token"] = token
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            finally:
                writer.close()
            if token is not None and response.get("error") == "unauthorized":
                response = {}  # endpoint file from an older run: use the local session
            if "error" in response:
                raise ValueError(response["error"])
            if "value" in response:
                if self.local:
                    await self.close()
                return response["value"]
        if sys.platform == "win32":
            if self.windows_backend is None:
                self.windows_backend = WindowsMcpBackend(load_config(), mode=self.mode, allow_live=self.allow_live)
            return await self.windows_backend.call(op, **args)
        if not self.local:
            self.local = Session(load_config())
        return await self.local.call(op, **args)


def build(bridge=None, host="127.0.0.1", port=8766, *, http=False, mode: str | None = None,
          allow_live: bool | None = None, include_windows_tools: bool | None = None):
    win_tools = include_windows_tools
    if win_tools is None:
        win_tools = isinstance(bridge, WindowsMcpBackend) or (
            sys.platform == "win32" and (bridge is None or isinstance(bridge, Bridge)))
    if bridge is None:
        bridge = Bridge(mode=mode, allow_live=allow_live)

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            await bridge.close()

    # Resolve the SDK lifespan forward reference before settings validation.
    Settings.model_rebuild()
    server = LocalHTTP if http else FastMCP
    m = server(
        "freefall",
        host=host,
        port=port,
        stateless_http=http,
        lifespan=None if http else lifespan,
    )

    @m.tool()
    async def freefall_observe():
        """Return the latest JPEG, frame sequence, mode, label and task states."""
        data = await bridge.call("observe")
        jpeg = data.pop("jpeg")
        return [
            TextContent(type="text", text=json.dumps(data)),
            ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
        ]

    @m.tool()
    async def freefall_run_task(
        text: str,
        mode: Mode | None = None,
        provider: str | None = None,
        decider: str | None = None,
    ) -> dict:
        """Start a task in `mode`, or in the app's current mode (Background by default; dry-run
        without the app). Poll freefall_task_status with task_id. Drive needs explicit app consent."""
        return await bridge.call(
            "run_task", text=text, mode=mode, provider=provider, decider=decider
        )

    @m.tool()
    async def freefall_task_status(id: int) -> dict:
        """Look up one task by numeric ID, including notes and completion state."""
        return await bridge.call("task_status", id=id)

    @m.tool()
    async def freefall_tasks() -> list[dict]:
        """List this session's active, queued, done and stopped tasks."""
        return await bridge.call("tasks")

    @m.tool()
    async def freefall_act(lines: list[str]) -> list[str]:
        """Run validated command lines in order through safety in the current mode. Coordinates are JPEG pixels."""
        return await bridge.call("act", lines=lines)

    @m.tool()
    async def freefall_point(instruction: str) -> list[str]:
        """Hand one short mouse step, e.g. 'Click the "Apply" button', to the pointer lane (Dexter).
        Its clicks, moves and scrolls run through safety in the current mode. Needs FREEFALL_POINTER
        and a client capturing one target app."""
        quoted = instruction.replace("\\", "\\\\").replace('"', '\\"')
        return await bridge.call("act", lines=[f'point "{quoted}"'])

    @m.tool()
    async def freefall_decide(questions: list[Decision]) -> list[dict]:
        """Ask predicate, choice (options) or score (levels) questions about the screen without acting."""
        return await bridge.call(
            "decide", questions=[q.model_dump() for q in questions]
        )

    @m.tool()
    async def freefall_stop() -> dict:
        """Cancel the current task and pending commands. A fresh frame is required to resume."""
        return await bridge.call("stop")

    @m.tool()
    async def freefall_set_mode(mode: Mode) -> dict:
        """Select a supported input mode while idle. Only the app can grant drive consent."""
        return await bridge.call("set_mode", mode=mode)

    if win_tools:
        @m.tool()
        async def freefall_observe_ocr(hwnd: int | None = None, use_prefetch: bool = False,
                                       rapid_fallback: bool = False) -> dict:
            """Read redacted text and bounding boxes from the foreground window or desktop."""
            return await bridge.call("observe_ocr", hwnd=hwnd, use_prefetch=use_prefetch, rapid_fallback=rapid_fallback)

        @m.tool()
        async def freefall_list_desktop_icons(query: str | None = None, use_cache: bool = True) -> dict:
            """List desktop icons, screen bounds and visibility, optionally filtered by name."""
            return await bridge.call("list_desktop_icons", query=query, use_cache=use_cache)

        @m.tool()
        async def freefall_guide_highlight(label: str, target_text: str | None = None,
                                           x: int | None = None, y: int | None = None,
                                           w: int | None = None, h: int | None = None,
                                           duration_s: float = 4.0) -> dict:
            """Preview or highlight a text target or screen rectangle without sending input."""
            return await bridge.call("guide_highlight", label=label, target_text=target_text,
                                     x=x, y=y, w=w, h=h, duration_s=duration_s)

        @m.tool()
        async def freefall_click_text(text: str, double_click: bool = False, target_scope: str = "auto") -> dict:
            """Locate text in auto, desktop or window scope. Only authorized live mode clicks."""
            return await bridge.call("click_text", text=text, double_click=double_click, target_scope=target_scope)

        @m.tool()
        async def freefall_open_target(target: str) -> dict:
            """Preview or open a safe Windows app, folder or drive."""
            return await bridge.call("open_target", target=target)

        @m.tool()
        async def freefall_window_action(action: str) -> dict:
            """Preview or perform minimize, maximize, close_window or close_tab on the foreground window."""
            return await bridge.call("window_action", action=action)

        @m.tool()
        async def freefall_click_anywhere(kind: str = "anywhere") -> dict:
            """Select a safe foreground point for anywhere or popup_close."""
            return await bridge.call("click_anywhere", kind=kind)

    return m


def run(http, *, mode: str | None = None):
    if mode is None and sys.platform == "win32":
        mode = os.getenv("FREEFALL_MCP_MODE") or load_config().mcp_default_mode
    if not http:
        return build(mode=mode, allow_live=mode == "live").run()
    host, port = http.rsplit(":", 1)
    if host != "127.0.0.1":
        raise ValueError("MCP HTTP requires 127.0.0.1")

    async def serve_http():
        # A shared local brain must survive individual stateless HTTP requests.
        bridge = Bridge(mode=mode, allow_live=mode == "live")
        try:
            await build(bridge, host, int(port), http=True).run_streamable_http_async()
        finally:
            await bridge.close()

    asyncio.run(serve_http())
