"""Windows MCP adapter and authenticated, local-only GUI transport."""
from __future__ import annotations

import asyncio
import hmac
import json
import math
import os
import re
import secrets
import socketserver
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from .. import _win32, app_index, instant, paths
from ..act.executor import Executor
from ..act.mapping import Mapping
from ..act.quartz import DryRunBackend
from ..act.windows import WindowsBackend
from ..agents import controller as agents, text_planner
from ..capture import desktop_uia, ocr_win
from ..capture.ring import FrameRing
from ..clock import SessionClock
from ..commands import Command, GUIDE_VERBS, parse_line
from ..config import Config, load_config
from ..redact import redact
from ..safety import KillSwitch
from ..safety.windows_kernel import WindowsActionKernel

_HOST = "127.0.0.1"
_LIMIT = 16 << 20


def discover_gui_bridge(path: Path | None = None) -> tuple[int, str, int] | None:
    try:
        data = json.loads((path or paths.mcp_bridge_path()).read_text(encoding="utf-8"))
        port, token, pid = data["port"], data["token"], data["pid"]
        if (type(port) is int and 1 <= port <= 65535 and type(pid) is int and pid > 0
                and isinstance(token, str) and re.fullmatch(r"[!-~]{32,}", token)):
            return port, token, pid
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


class GuiBridgeServer:
    def __init__(self, handler, path: Path | None = None):
        self.path = path or paths.mcp_bridge_path()
        self.handler = handler
        self._lock = threading.Lock()
        self._server = None

    def start(self):
        if self._server:
            return self
        owner = self
        token = secrets.token_urlsafe(32)

        class Request(socketserver.StreamRequestHandler):
            timeout = 15

            def handle(self):
                try:
                    raw = self.rfile.readline(_LIMIT)
                    if not raw.endswith(b"\n"):
                        return
                    data = json.loads(raw)
                    supplied = data.get("token")
                    if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), token.encode()):
                        result = {"error": "unauthorized"}
                    elif not isinstance(data.get("op"), str) or not isinstance(data.get("args"), dict):
                        result = {"error": "invalid_request"}
                    else:
                        with owner._lock:
                            result = owner.handler(data["op"], data["args"])
                    reply = json.dumps(result, ensure_ascii=False).encode("utf-8")
                except Exception:
                    reply = b'{"ok":false,"error":"bridge_error"}'
                self.wfile.write(reply + b"\n")

        server = socketserver.ThreadingTCPServer((_HOST, 0), Request)
        server.daemon_threads = True
        self.port, self.token = server.server_address[1], token
        self._thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", dir=self.path.parent, encoding="utf-8", delete=False) as f:
                tmp = Path(f.name)
                json.dump(dict(port=self.port, token=token, pid=os.getpid()), f)
            self._thread.start()
            tmp.replace(self.path)
        except BaseException:
            if self._thread.is_alive():
                server.shutdown()
            server.server_close()
            if tmp:
                tmp.unlink(missing_ok=True)
            raise
        self._server = server
        return self

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join()
            self._server = None
            if discover_gui_bridge(self.path) == (self.port, self.token, os.getpid()):
                self.path.unlink(missing_ok=True)

    __enter__ = start

    def __exit__(self, *exc):
        self.stop()


async def call_gui_bridge(op: str, args: dict, *, path: Path | None = None,
                          timeout_s: float = 15.0) -> dict | None:
    endpoint = discover_gui_bridge(path)
    if not endpoint:
        return None
    port, token, _ = endpoint
    sent = False
    try:
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_connection(_HOST, port, limit=_LIMIT)
            try:
                writer.write(json.dumps(dict(op=op, args=args, token=token)).encode("utf-8") + b"\n")
                sent = True
                await writer.drain()
                result = json.loads(await reader.readline())
                if not isinstance(result, dict):
                    raise ValueError("invalid reply")
                return None if result.get("error") == "unauthorized" else result
            finally:
                writer.close()
    except (OSError, ValueError, RecursionError):
        # A lost acknowledgement must never replay a potentially completed action.
        return _blocked("bridge_outcome_unknown") if sent else None


def _scrub(value):
    if isinstance(value, dict):
        return {_scrub(str(k)): "[redacted]" if re.search(
            r"token|password|secret|authorization|api.?key|image|jpeg|base64|cookie", str(k), re.I
        ) else _scrub(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_scrub(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        value = re.sub(r"(?i)(?:bearer\s+|(?:token|password|secret|api.?key)\s*[:=]\s*)\S+|"
                       r"[a-z0-9_+/=-]{32,}", "[redacted]", redact(value))
        return value[:200]
    return value


class McpAuditLogger:
    def __init__(self, path: Path | None = None):
        self.path = path or paths.mcp_audit_log_path()
        self._lock = threading.Lock()

    def log(self, tool, mode, ok, status, duration_ms, args):
        try:
            row = dict(ts=datetime.now(timezone.utc).isoformat(), tool=tool, mode=mode,
                       ok=ok, status=status, duration_ms=round(duration_ms, 2), args=args)
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(_scrub(row), ensure_ascii=False, allow_nan=False) + "\n")
        except (OSError, ValueError, TypeError, RecursionError):
            pass


def _blocked(reason):
    return dict(ok=False, acted=False, blocked=True, reason=reason)


def _norm(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


class _Denied(ValueError):
    pass


def _require(check):
    if not check.allowed:
        raise _Denied(check.reason)


class WindowsMcpBackend:
    def __init__(self, config: Config | None = None, *, mode: str | None = None,
                 allow_live: bool | None = None, bridge_path: Path | None = None,
                 audit_path: Path | None = None, kernel: WindowsActionKernel | None = None,
                 controller: agents.TriAgentController | None = None):
        self.config = config or load_config()
        if mode is None:
            mode = os.getenv("FREEFALL_MCP_MODE") or self.config.mcp_default_mode or "dry-run"
        self.allow_live = allow_live if isinstance(allow_live, bool) else mode == "live"
        self.mode = self._mode("dry-run" if mode in ("live", "drive") and not self.allow_live else mode)
        self.killswitch = KillSwitch()
        self.kernel = kernel or WindowsActionKernel(self.config, killswitch=self.killswitch)
        self.controller = controller or agents.TriAgentController(self.config)
        self.bridge_path = bridge_path
        self.audit = McpAuditLogger(audit_path)
        self.clock = SessionClock()
        self.ring = FrameRing(size=1)
        self.frame = None
        self.tasks = {}
        self._lock = asyncio.Lock()
        self._job = None

    def _mode(self, mode):
        if mode in ("drive", "live"):
            if not self.allow_live:
                raise ValueError("live mode requires explicit local user consent (set --mode live / FREEFALL_MCP_MODE=live or enable in Freefall GUI)")
            return "live"
        if mode not in ("dry-run", "guide"):
            raise ValueError("unsupported Windows mode")
        return mode

    def set_mode(self, new_mode):
        self.mode = self._mode(new_mode)
        return {"mode": self.mode}

    async def close(self):
        self.killswitch.trigger("mcp_stop")
        self.controller.cancel_session()
        if self._job and not self._job.done():
            self._job.cancel()
            await asyncio.gather(self._job, return_exceptions=True)
            self.tasks[len(self.tasks)]["status"] = "stopped"

    @contextmanager
    def _monitor(self, mode):
        monitor = None
        try:
            if mode == "live":
                if not self.allow_live or self.killswitch.stopped:
                    raise _Denied("emergency_stop")
                if sys.platform != "win32":
                    raise _Denied("killswitch_hook_unavailable")
                try:
                    monitor, error = self.kernel.start_live_monitor(self.killswitch)
                except Exception as exc:
                    raise _Denied("killswitch_hook_unavailable") from exc
                if not monitor or error:
                    raise _Denied("killswitch_hook_unavailable")
                self._check_stop()
            yield
        finally:
            if monitor:
                monitor.stop()

    def _check_stop(self):
        if self.killswitch.stopped:
            raise _Denied("emergency_stop")

    async def call(self, op: str, **args):
        start = time.monotonic()
        mode = self.mode
        ok, status = False, "error"
        try:
            if op == "stop":
                await self.close()
                await call_gui_bridge("stop", {}, path=self.bridge_path)
                result = {"stopped": True}
            elif op == "tasks":
                result = list(self.tasks.values())
            elif op == "task_status":
                result = self.tasks[args["id"]]
            else:
                async with self._lock:
                    mode = self.mode
                    try:
                        result = await self._dispatch(op, args)
                    except _Denied as exc:
                        if op in ("act", "point"):
                            status = str(exc) or "denied"
                            raise
                        result = _blocked(str(exc))
                    except ValueError as exc:
                        if "explicit local user consent" in str(exc):
                            status = "denied:live_requires_consent"
                        raise
            ok = not isinstance(result, dict) or bool(result.get("ok", "error" not in result))
            status = "ok" if ok else result.get("reason", "error")
            return result
        finally:
            self.audit.log(op, mode, ok, status, (time.monotonic() - start) * 1000, args)

    async def _gui(self, op, args):
        return await call_gui_bridge(op, args, path=self.bridge_path)

    def _foreground(self, desktop=False):
        _require(self.kernel.check_foreground(allow_desktop=desktop, allow_console=False))

    async def _dispatch(self, op, a):
        if op == "set_mode":
            return self.set_mode(a["mode"])
        if op in ("observe_ocr", "list_desktop_icons"):
            result = await self._gui(op, a)
            if result is None:
                try:
                    return self._ocr(**a) if op == "observe_ocr" else self._icons(**a)
                except PermissionError as exc:
                    raise _Denied("uipi_blocked") from exc
                except text_planner.UnsafeWindow as exc:
                    raise _Denied(str(exc) or "unsafe_window") from exc
            if "error" in result or result.get("ok") is False:
                return _blocked("gui_observation_failed")
            if op == "observe_ocr":
                boxes = [
                    {
                        "id": b["id"],
                        "text": redact(str(b["text"])),
                        "x": b["x"],
                        "y": b["y"],
                        "w": b["w"],
                        "h": b["h"],
                    }
                    for b in result["boxes"]
                ]
                return dict(
                    hwnd=result["hwnd"],
                    title=redact(str(result["title"])),
                    rect=result["rect"],
                    class_name=str(result["class_name"]),
                    boxes=boxes,
                )
            icons = [
                {
                    "name": redact(str(i["name"])),
                    "bbox": i["bbox"],
                    "center": i["center"],
                    "visible": bool(i["visible"]),
                }
                for i in result["icons"]
            ]
            return dict(count=len(icons), icons=icons)
        if op == "guide_highlight":
            return await self._highlight(**a)
        if op == "observe":
            frame = await self._capture()
            return dict(jpeg=frame.b64(), seq=frame.seq, label=frame.label, mode=self.mode,
                        tasks=list(self.tasks.values()))
        if op == "decide":
            from ..decide import Question, get_decider
            answers = await get_decider(self.config.decider, self.config).decide(
                [Question(**q) for q in a["questions"]], images=[await self._capture()])
            return [asdict(answer) for answer in answers]
        if op == "open_target":
            _require(self.kernel.validate_open_target_safe(a["target"]))
        if op == "window_action" and a["action"] not in ("minimize", "maximize", "close_window", "close_tab"):
            raise ValueError("invalid window action")
        if op == "click_anywhere" and a.get("kind", "anywhere") not in ("anywhere", "popup_close"):
            raise ValueError("invalid click kind")
        if op == "click_text":
            if not _norm(a["text"]) or a.get("target_scope", "auto") not in ("auto", "desktop", "window"):
                raise ValueError("invalid text or scope")
        self._check_stop()
        if op == "run_task":
            return await self._task(a)
        with self._monitor(self.mode):
            if op == "point":
                return await self._act(["point " + json.dumps(a["instruction"], ensure_ascii=False)])
            if op == "act":
                return await self._act(a["lines"])
            if op in ("window_action", "click_anywhere"):
                self._foreground()
            live = self.mode == "live"
            if live and op in ("click_text", "open_target", "window_action", "click_anywhere"):
                if op == "click_text":
                    self._foreground(True)
                result = await self._gui(op, a)
                if result is not None:
                    return result
                self._check_stop()
                if op in ("window_action", "click_anywhere"):
                    self._foreground()
            if op == "click_text":
                return await self._click(**a)
            if op == "click_anywhere":
                text = "点击任意区域" if a.get("kind", "anywhere") == "anywhere" else "关弹窗"
                return await self._screen(text, self.mode)
            preview = dict(mode=self.mode, acted=False, preview=True, ok=True)
            if op == "open_target":
                target = a["target"]
                drive = instant.extract_drive_letter(target)
                match = None if drive else app_index.resolve_app_target(target)
                if not live:
                    return dict(preview, target=target, drive=drive, path=match.path if match else None)
                self._check_stop()
                ok, detail = agents.open_windows_target(target)
                ocr_win.invalidate_cache(reason=op)
                return dict(ok=ok, acted=ok, mode=self.mode, detail=redact(detail))
            if op == "window_action":
                if not live:
                    return dict(preview, action=a["action"])
                self._check_stop()
                outcome = _win32.execute_window_action(a["action"])
                ocr_win.invalidate_cache(reason=op)
                return dict(asdict(outcome), mode=self.mode, acted=outcome.ok)
            raise ValueError("unknown operation")

    @staticmethod
    def _ocr(hwnd=None, use_prefetch=False, rapid_fallback=False):
        view = text_planner.observe(use_prefetch, None, local_only=True,
                                    rapid_fallback=rapid_fallback, allow_desktop=True)
        if hwnd is not None and hwnd != view.hwnd:
            raise _Denied("window_changed")
        boxes = []
        for index, box in enumerate(view.boxes, 1):
            x, y, right, bottom = box.bbox
            boxes.append(dict(id=index, text=redact(box.text), x=x, y=y, w=right-x, h=bottom-y))
        return dict(hwnd=view.hwnd, title=redact(view.title), class_name=view.window_class,
                    rect=view.rect, boxes=boxes)

    @staticmethod
    def _icons(query=None, use_cache=True):
        icons = []
        for icon in desktop_uia.list_desktop_icons(use_cache=use_cache):
            if query and _norm(query) not in _norm(icon.name):
                continue
            visible = not icon.offscreen and desktop_uia.is_desktop_point_visible(*icon.center)
            icons.append(dict(name=redact(icon.name), bbox=icon.bbox, center=icon.center, visible=visible))
        return dict(count=len(icons), icons=icons)

    def _locate(self, text, scope):
        key = _norm(text)
        if not key:
            raise ValueError("empty target")
        if scope != "window":
            icons = [i for i in self._icons(text, False)["icons"] if i["visible"] and _norm(i["name"]) == key]
            if len(icons) > 1:
                raise _Denied("ambiguous_target")
            if icons:
                return icons[0]["name"], icons[0]["bbox"], 0
        if scope != "desktop":
            view = text_planner.observe(False, None, local_only=True, allow_desktop=True)
            hits = [b for b in view.boxes if _norm(b.text) == key]
            if len(hits) > 1:
                raise _Denied("ambiguous_target")
            if hits and (view.hwnd or scope == "auto"):
                return redact(hits[0].text), hits[0].bbox, view.hwnd
        raise _Denied("target_not_found")

    async def _highlight(self, label, target_text=None, x=None, y=None, w=None, h=None, duration_s=4.0):
        if all(v is None for v in (x, y, w, h)) and target_text:
            _, (x, y, right, bottom), _ = self._locate(target_text, "auto")
            w, h = right-x, bottom-y
        if None in (x, y, w, h) or w <= 0 or h <= 0 or not duration_s > 0:
            raise ValueError("invalid highlight bounds or duration")
        base = dict(ok=True, acted=False, mode=self.mode, bbox=(x, y, x+w, y+h), label=label)
        if self.mode == "dry-run":
            return dict(base, preview=True)
        result = await self._gui("guide_highlight", dict(label=label, x=x, y=y, w=w, h=h, duration_s=duration_s))
        if result is None:
            return dict(base, shown_via_gui=False, duration_s=duration_s)
        return {**base, **result, "acted": False, "ok": result.get("ok", "error" not in result)}

    async def _click(self, text, double_click=False, target_scope="auto"):
        name, bbox, hwnd = self._locate(text, target_scope)
        left, top, right, bottom = bbox
        x, y = int((left+right)//2), int((top+bottom)//2)
        clicks = 2 if double_click else 1
        data = dict(ok=True, mode=self.mode, acted=False, matched=name, x=x, y=y, clicks=clicks)
        if self.mode == "dry-run":
            return dict(data, preview=True)
        if self.mode == "guide":
            highlight = await self._highlight(name, x=left, y=top, w=right-left, h=bottom-top)
            return {**data, **highlight, "acted": False}

        def validate():
            self._check_stop()
            self._foreground(not hwnd)
            _require(self.kernel.check_point(x, y, expected_hwnd=hwnd, allow_desktop=not hwnd))
            return True

        validate()
        clicks = _win32.decide_click_count_at(x, y, requested_count=clicks, smart_double=True).click_count
        executor = Executor(WindowsBackend(), self.clock, self.killswitch, live=True)
        try:
            guard = agents._ClickGuard(self.killswitch, None)
            guard.allow_hwnd(hwnd)
            if not await agents._post_click(executor, guard, x, y, "left", clicks, validate_point=validate):
                raise _Denied(guard.reason or "interrupted")
            return dict(data, acted=True, clicks=clicks)
        finally:
            executor.release_all()
            ocr_win.invalidate_cache(reason="post_click")

    async def _capture(self):
        from ..capture.backends import make_backend
        from ..capture.capturer import Capturer
        from ..capture.displays import pick_display

        display = pick_display(self.config.display)
        capture = Capturer(make_backend("auto"), display, self.clock,
                           max_edge=self.config.max_edge, jpeg_quality=self.config.jpeg_quality).start()
        try:
            if not await capture.ring.wait_first():
                raise ValueError("no screen frame")
            self.frame = self.ring.push(capture.ring.newest())
            self.frame.label = f"screen {display.display_id}"
            return self.frame
        finally:
            capture.stop()

    async def _act(self, lines):
        live, guide = self.mode == "live", self.mode == "guide"
        frame = self.frame
        commands = []
        for line in lines:
            cmd = parse_line(line, width=frame.width if frame else None, height=frame.height if frame else None)
            if not isinstance(cmd, Command):
                raise ValueError("invalid command")
            _require(self.kernel.check_command(cmd, guide=guide, switch=self.killswitch))
            if guide and cmd.verb not in GUIDE_VERBS:
                raise _Denied("guide_mode")
            if cmd.verb == "open":
                _require(self.kernel.validate_open_target_safe(cmd.args["text"]))
                cmd.args["target"] = cmd.args["text"]
            commands.append(cmd)
        if len(commands) == 1 and commands[0].verb == "point":
            return await self._screen_point(commands[0].args["text"])
        executor = Executor(WindowsBackend() if live else DryRunBackend(), self.clock,
                            self.killswitch, live=live, guide_mode=guide)
        output = []
        try:
            for cmd in commands:
                self._check_stop()
                checks = [self.kernel.check_foreground(allow_desktop=False, allow_console=False)]
                for suffix in ("", "1", "2"):
                    if "x"+suffix in cmd.args and "y"+suffix in cmd.args:
                        if not frame:
                            raise _Denied("observe_required")
                        xy = Mapping.for_frame(frame).to_global(cmd.args["x"+suffix], cmd.args["y"+suffix])
                        checks.append(self.kernel.check_point(*xy))
                if cmd.args.get("key") == "mouse":
                    from ..capture.displays import cursor_position
                    checks.append(self.kernel.check_point(*cursor_position()))
                for check in checks:
                    if self.mode != "dry-run":
                        _require(check)
                if cmd.verb == "point":
                    raise _Denied("point_requires_single_step")
                result = await executor.execute(cmd, frame)
                if result.error:
                    raise _Denied(result.error)
                if self.mode == "dry-run":
                    reasons = [check.reason for check in checks if not check.allowed]
                    warning = f" (live blocked: {', '.join(reasons)})" if reasons else ""
                    output.append(f"{cmd.verb}: simulated{warning}")
                else:
                    output.append(f"{cmd.verb}: {self.mode}")
            return output
        finally:
            executor.release_all()
            if live:
                ocr_win.invalidate_cache(reason="post_click")

    async def _screen(self, text, mode, **options):
        self._check_stop()
        result = await self.controller.run_screen_task(text, live=mode == "live", guide=mode == "guide",
                                                       killswitch=self.killswitch, **options)
        data = result if isinstance(result, dict) else result.to_dict()
        meta = data.get("meta") or {}
        if mode == "guide" and meta.get("bbox"):
            x, y, r, b = meta["bbox"]
            shown = await self._highlight(meta.get("hint", text), x=x, y=y, w=r-x, h=b-y)
            data["shown_via_gui"] = shown.get("shown_via_gui", False)
        return dict(data, mode=mode, acted=mode == "live" and data["ok"] and not meta.get("guide")
                    and meta.get("acted", True))

    async def _screen_point(self, instruction):
        if self.mode == "guide":
            raise _Denied("guide_mode")
        self._foreground()
        result = await self._screen(instruction, self.mode, max_turns=1)
        return [redact(result.get("output") or result.get("error") or "point")]

    async def _task(self, args):
        mode = self._mode(args.get("mode") or self.mode)
        if self._job and not self._job.done():
            raise _Denied("task_in_progress")
        task_id = len(self.tasks) + 1
        state = dict(id=task_id, task_id=task_id, mode=mode, status="queued")
        self.tasks[task_id] = state

        async def run():
            async with self._lock:
                start = time.monotonic()
                state["status"] = "running"
                try:
                    with self._monitor(mode):
                        result = await self._screen(args["text"], mode, provider_spec=args.get("provider"),
                                                    decider_spec=args.get("decider"))
                    state.update(status="done" if result["ok"] else "failed", result=result)
                except asyncio.CancelledError:
                    state.update(status="stopped")
                    raise
                except Exception as exc:
                    state.update(status="failed", error=redact(str(exc)))
                finally:
                    self.audit.log("run_task", mode, state["status"] == "done", state["status"],
                                   (time.monotonic() - start) * 1000, {"task_id": task_id})

        self._job = asyncio.create_task(run())
        return state.copy()
