"""Unified Windows Tri-Agent Controller for Freefall.

Controls three execution targets alongside Freefall's own screen-use engine:
1. Local Codex CLI (reuses WindowsApps OpenAI.Codex or PATH codex, ChatGPT login)
2. Antigravity (official ConversationService HTTP+JSON API when env is present,
   with native Windows desktop window focus + clipboard handoff fallback)
3. Configured chat providers and the legacy DeepSeek API
"""
from __future__ import annotations

import asyncio
import ctypes
import difflib
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import weakref
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from dataclasses import dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .. import instant
from ..app_index import resolve_app_target
from ..capture import uia_tier0
from ..capture.uia_tier0 import is_ocr_fallback_allowed
from ..config import Config, load_config, split_spec
from ..guide_overlay import GuideAnnotation
from ..providers import chatgpt, presets, structured
from ..providers.base import Message, ProviderError
from ..redact import redact
from ..safety.windows_kernel import CONSOLE_WINDOW_CLASSES as _CONSOLE_WINDOW_CLASSES
from ..safety.windows_kernel import WindowsActionKernel
from .session_memory import SessionMemory, Turn

CLICK_MOVE_SETTLE_MS = 20
CLICK_HOLD_MS = 50
CLICK_POST_MS = 5
MULTI_STEP_GAP_MS = 120
WAIT_POLL_MS = 120
OCR_RESCAN_MAX_RETRIES = 4
OCR_RESCAN_INTERVAL_MS = 260
OCR_FAST_BUDGET_S = 1.8
_VOICE_CONTEXT = (
    "处理语音指令时，仅在当前屏幕 OCR 文本和活动窗口上下文能唯一确认目标时纠正同音字。"
    "不得臆造屏幕中不存在的控件，目标有歧义时请用户澄清。"
)


def _voice_system(system: str | None) -> str:
    return f"{system}\n{_VOICE_CONTEXT}" if system else _VOICE_CONTEXT


def _needs_pinyin_check(label, hit):
    return (bool(re.search("[一-鿿]", label)) and hit is not None
            and getattr(hit, "match_type", "exact") not in {"exact", "stitched_exact", "substring"})


def _rerank_ocr_frame(img, target, *, hwnd, dpi, mode, focus, exclude, tier, readable=False):
    """Read the same frame's cached candidates. Never trust a lone fuzzy OCRMatch."""
    from ..capture import ocr_win as ocr

    # search_text exposes only the winner. Mirror find_text_on_image's cache key
    # and require an exact frame hash. A cache miss/invalidation fails closed.
    cache = ocr._OCR_CACHE
    generation = cache.generation
    full = (0, 0, img.width, img.height)
    roi = full
    if focus is not None:
        rect = tuple(max(0, min(bound, round(coord)))
                     for coord, bound in zip(focus, img.size * 2))
        if rect[2] > rect[0] and rect[3] > rect[1]:
            roi = rect
    limit = ocr.EXPLORER_WINRT_LIMIT if mode == "explorer" else 1600
    regions = [roi]
    if roi != full and mode != "explorer":
        regions.append(full)
    # WinRT precedes RapidOCR. Cropped fast passes use 1024, including Explorer.
    passes = [("winrt_full" if region == full else "winrt_roi", region, limit)
              for region in regions]
    for region in regions:
        passes.append(("rapid_fast", region, ocr.RAPID_MAX_SIDE if region == full else 1024))
        passes.append(("rapid_high", region, ocr.RAPID_MAX_SIDE))
    # A readable opening/Explorer miss terminates the native scan before RapidOCR.
    # Ignore any RapidOCR entries left by an earlier scan of that same image.
    native_only = readable and mode in {"explorer", "opening"}
    tiers = ("winrt_roi", "winrt_full")
    if tier:
        tiers = (tier,)
    elif not native_only:
        tiers += ("rapid_fast", "rapid_high")
    hashes = {}
    for name, region, size in passes:
        if name not in tiers:
            continue
        key = (hwnd, region, dpi, mode or "default", generation, focus, exclude, size, img.size)
        if region not in hashes:
            hashes[region] = ocr.compute_frame_hash(img if region == full else img.crop(region))
        boxes = cache.get(key, name, hashes[region])
        if not boxes:
            continue
        visible = []
        for box in boxes:
            x, y, r, b = box.bbox
            if not (roi[0] <= x < r <= roi[2] and roi[1] <= y < b <= roi[3]):
                continue
            if exclude and x < exclude[2] and r > exclude[0] and y < exclude[3] and b > exclude[1]:
                continue
            visible.append(box)
        candidates = ocr.stitch_wide_kerning_lines(visible)
        ranked = instant.rank_ocr_pinyin(target, [b.text for b in candidates])
        if generation != cache.generation:
            return None
        if ranked is None:
            if native_only and any(box.text.strip() for box in boxes):
                break
            continue
        index, score = ranked
        box = candidates[index]
        x, y, r, b = box.bbox
        return ocr.OCRMatch(target, box.text, score, (x + r) / 2, (y + b) / 2,
                            r - x, b - y, "pinyin_ranked", name)
    return None


def _delay(name: str, default_ms: int) -> float:
    try:
        return max(0, int(os.getenv(f"FREEFALL_{name}_MS", str(default_ms)))) / 1000
    except ValueError:
        return default_ms / 1000


def _aborted(event) -> bool:
    return event.is_set() if hasattr(event, "is_set") else getattr(event, "stopped", False)


def _interruptible_sleep(seconds: float, abort_event=None) -> bool:
    deadline = time.monotonic() + seconds
    while not _aborted(abort_event):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))
    return True


async def _async_interruptible_sleep(seconds: float, abort_event=None) -> bool:
    deadline = time.monotonic() + seconds
    while not _aborted(abort_event):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.01, remaining))
    return True


class _ClickGuard:
    """Latch cancellation so even a transient observed switch invalidates the frame."""

    def __init__(self, switch, voice_cancelled):
        from .._win32 import inspect_foreground_window

        self.switch = switch
        self.voice_cancelled = voice_cancelled
        self.inspect = inspect_foreground_window
        self.initial = self.inspect()
        self.raw_hwnd = self.initial.hwnd
        self.initial_hwnd = getattr(self.initial, "root_hwnd", None) or self.initial.hwnd
        self.reason = ""
        self.cancelled = False
        self.target_hwnd = None

    def allow_hwnd(self, hwnd):
        self.target_hwnd = hwnd or None

    @property
    def stopped(self):
        if self.cancelled:
            return True
        if self.switch.stopped:
            self.reason = "emergency_stop"
        elif self.voice_cancelled and self.voice_cancelled():
            self.reason = "voice_cancelled"
        else:
            info = self.inspect()
            current = getattr(info, "root_hwnd", None) or info.hwnd
            if info.hwnd != self.raw_hwnd and info.hwnd != current:
                from .._win32 import root_window
                current = root_window(info.hwnd)
            if current != self.initial_hwnd:
                if self.target_hwnd and current == self.target_hwnd:
                    self.initial_hwnd = current
                    self.target_hwnd = None
                else:
                    self.reason = "window_changed"
        self.cancelled = bool(self.reason)
        return self.cancelled


class _InFlightTimeoutError(TimeoutError):
    """The worker started but its safety decision is still unknown."""


async def _screen_lookup(pool, guard, operation, deadline=None):
    """Include scheduling time. Late safety vetoes still prohibit OCR."""
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError
    notify = [(asyncio.get_running_loop(), asyncio.Event())]
    raw_fut = pool.submit(operation)

    def _signal(_f):
        pair = notify[0]
        if pair is None:
            return
        loop, done = pair
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:
            pass  # The dispatch loop may have closed before the worker returned.

    # The loop notification can lag completion. Only the executor knows whether
    # cancellation prevented execution or a worker already has a verdict.
    try:
        raw_fut.add_done_callback(_signal)
        while not raw_fut.done():
            if guard.stopped:
                raw_fut.cancel()
                return None
            remaining = 0.015 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(notify[0][1].wait(), timeout=min(0.015, remaining))
            except asyncio.TimeoutError:
                pass
    except asyncio.CancelledError:
        if not raw_fut.done():
            raw_fut.cancel()
        raise
    finally:
        notify[0] = None
    if guard.stopped:
        if not raw_fut.done():
            raw_fut.cancel()
        elif not raw_fut.cancelled():
            raw_fut.exception()
        return None
    if not raw_fut.done():
        if raw_fut.cancel():
            raise TimeoutError
        if not raw_fut.done():
            raise _InFlightTimeoutError
    if raw_fut.cancelled():
        raise TimeoutError
    if deadline is not None and time.monotonic() >= deadline:
        exc = raw_fut.exception()
        if isinstance(exc, PermissionError):
            raise exc
        if exc is None:
            result = raw_fut.result()
            if getattr(result, "status", None) in uia_tier0.SAFETY_VETO_STATUSES:
                return result
        raise TimeoutError
    return raw_fut.result()


@dataclass(frozen=True)
class _Tier0Lookup:
    status: str
    deadline: float
    generation: int = 0
    candidate: uia_tier0.ControlCandidate | None = None
    bypass_cache: bool = False
    wall_deadline: float = float("inf")
    allow_ocr: bool = True
    outcome_gate: uia_tier0.SnapshotOutcomeGate | None = None


def _invalidate_tier0(status: str) -> None:
    from ..capture.ocr_win import invalidate_cache

    reason = {
        "empty_tree": "uia_empty_tree",
        "miss": "uia_complete_miss", "negative_cache_hit": "uia_negative_cache_hit",
        "disabled": "uia_target_disabled", "ambiguous": "uia_target_ambiguous",
        "renamed": "uia_target_mismatch", "identity_mismatch": "uia_target_mismatch",
    }.get(status, "uia_target_changed")
    invalidate_cache(reason=reason)


def _ocr_integrity_veto(info, live_info, *, expected_hwnd=None, expected_pid=None) -> str | None:
    if live_info is None:
        return "unknown_integrity"
    if any(getattr(window, "uipi_blocked", False) for window in (info, live_info)):
        return "blocked_integrity"
    if any(getattr(window, "blocked_reason", None) in {"no_foreground_window", "unknown_integrity"}
           for window in (info, live_info)):
        return "unknown_integrity"
    live_hwnd = getattr(live_info, "root_hwnd", None) or getattr(live_info, "hwnd", 0)
    if type(live_hwnd) is not int or live_hwnd <= 0:
        return "unknown_integrity"
    pid = getattr(live_info, "pid", None)
    if (type(pid) is not int or pid <= 0 or pid == os.getpid()
            or getattr(live_info, "blocked_reason", None) == "self_process"):
        return "unknown_integrity"
    integrity = uia_tier0._integrity_status(pid)
    if integrity != "allowed":
        return "blocked_integrity" if integrity == "blocked_integrity" else "unknown_integrity"
    if expected_hwnd is None:
        expected_hwnd = getattr(info, "root_hwnd", None) or getattr(info, "hwnd", 0)
    if expected_pid is None:
        expected_pid = getattr(info, "pid", None)
    if (type(expected_hwnd) is not int or expected_hwnd <= 0
            or type(expected_pid) is not int or expected_pid <= 0 or expected_pid == os.getpid()):
        return "unknown_integrity"
    if live_hwnd != expected_hwnd or pid != expected_pid:
        return "window_changed"
    return None


class _Tier0Router:
    """Share one lazy provider, including its breaker, across dispatch's shallow copies."""

    def __init__(self, config: Config | None = None) -> None:
        self._config = config or Config()
        self._lock = threading.Lock()
        self._provider: uia_tier0.Tier0Provider | None = None

    def _get_provider(self) -> uia_tier0.Tier0Provider:
        with self._lock:
            if self._provider is None:
                self._provider = uia_tier0.Tier0Provider(
                    negative_cache_ttl_s=self._config.uia_tier0_negative_cache_s,
                )
                self._cleanup = weakref.finalize(self, self._provider.close, timeout_s=0)
            return self._provider

    def cancel(self) -> None:
        # The Esc hook must never wait for construction, teardown or native calls.
        provider = self._provider
        if provider is not None:
            provider.cancel()

    def close(self) -> None:
        with self._lock:
            if self._provider is not None:
                self._cleanup()
                self._provider = None

    @staticmethod
    async def _call(
        pool, guard, operation, deadline, *, fail_closed_timeout: bool = True,
        outcome_gate: uia_tier0.SnapshotOutcomeGate | None = None,
    ):
        try:
            return await _screen_lookup(pool, guard, operation, deadline)
        except TimeoutError as exc:
            in_flight = isinstance(exc, _InFlightTimeoutError)
            if not fail_closed_timeout and outcome_gate is not None:
                veto = outcome_gate.claim_timeout_fallback()
                if veto is not None:
                    return uia_tier0.RevalidateResult(veto, error="VetoPublished")
            status = "unknown_integrity" if fail_closed_timeout and in_flight else "timeout"
            return uia_tier0.RevalidateResult(status, error="InFlightTimeout" if in_flight else None)
        except PermissionError:
            return uia_tier0.RevalidateResult("blocked_integrity")
        except Exception as exc:
            return uia_tier0.RevalidateResult("error", error=type(exc).__name__)

    async def locate(
        self, label: str, hwnd: int, exclude_rect: tuple[float, float, float, float] | None,
        pool: ThreadPoolExecutor, guard: _ClickGuard,
    ) -> _Tier0Lookup:
        budget_ms = max(50, min(uia_tier0.MAX_BUDGET_MS, int(self._config.uia_tier0_budget_ms)))
        budget_s = budget_ms / 1000
        # On Windows Python 3.12 the monotonic clock can tick in ~16 ms steps.
        # Bound the same interval at high resolution as well, including focus and sleeps.
        wall_deadline = time.perf_counter() + budget_s
        deadline = time.monotonic() + budget_s
        name = uia_tier0._normalize(label)
        if name == "[password]":
            return _Tier0Lookup("password", deadline)
        if not name or instant._RISKY_OCR.search(name.replace(" ", "")):
            return _Tier0Lookup("unsafe_label", deadline)

        def excluded(cand: uia_tier0.ControlCandidate) -> bool:
            x, y = cand.rect.center
            return bool(exclude_rect and exclude_rect[0] <= x <= exclude_rect[2]
                        and exclude_rect[1] <= y <= exclude_rect[3])

        provider = self._get_provider()
        generation = provider.generation
        changed = mismatch = False

        def finish(status: str, *, outcome_gate: uia_tier0.SnapshotOutcomeGate | None = None) -> _Tier0Lookup:
            # A failed rescan cannot turn affirmative evidence of a rename into an OCR miss.
            if mismatch and status not in {
                "blocked_integrity", "unknown_integrity", "cancelled", "disabled", "ambiguous",
            }:
                status = "identity_mismatch"
            return _Tier0Lookup(status, deadline, generation, bypass_cache=changed, outcome_gate=outcome_gate)

        for _ in range(2):
            gate = uia_tier0.SnapshotOutcomeGate()
            snap = await self._call(pool, guard, partial(
                provider.snapshot, hwnd, deadline=deadline, generation=generation, outcome_gate=gate,
            ), deadline, fail_closed_timeout=False, outcome_gate=gate)
            if snap is None:
                return finish("cancelled")
            if snap.status in uia_tier0.SAFETY_VETO_STATUSES:
                if snap.status not in {"blocked_integrity", "unknown_integrity"}:
                    _invalidate_tier0(snap.status)
                return finish(snap.status)
            if snap.status != "ok":
                if snap.status == "timeout":
                    veto = gate.claim_timeout_fallback()
                    if veto is not None:
                        return finish(veto)
                    _invalidate_tier0("timeout")
                    changed = True
                    return finish("timeout", outcome_gate=gate)
                if snap.status == "empty_tree" and (snap.negative_cache_hit or not snap.truncated):
                    _invalidate_tier0("negative_cache_hit" if snap.negative_cache_hit else "empty_tree")
                    changed = True
                if snap.status in {"drifted", "missing"}:
                    _invalidate_tier0(snap.status)
                    changed = True
                    status = snap.status
                    continue
                return finish(snap.status)
            if snap.hwnd != hwnd:
                return finish("incomplete")
            matches = [c for c in snap.candidates if uia_tier0._normalize(c.name) == name]
            if len(matches) > 1:
                _invalidate_tier0("ambiguous")
                return finish("ambiguous")
            if matches and not matches[0].is_enabled:
                _invalidate_tier0("disabled")
                return finish("disabled")
            if snap.truncated:
                return finish("incomplete")
            target = matches[0] if matches else None
            if (target is None or target.is_password or target.is_offscreen
                    or not target.rect.is_valid() or excluded(target)):
                _invalidate_tier0("miss")
                changed = True
                return finish("miss")
            if target.hwnd and target.hwnd != hwnd:
                _invalidate_tier0("identity_mismatch")
                return finish("identity_mismatch")

            check = await self._call(pool, guard, partial(
                provider.revalidate, target, hwnd=hwnd, budget_ms=150,
                deadline=deadline, generation=generation,
            ), deadline)
            if check is None:
                return finish("cancelled")
            status = check.status
            if status == "timeout":
                return _Tier0Lookup(status, deadline, generation, bypass_cache=changed, allow_ocr=False)
            if status == "ok":
                live = check.candidate
                if (live is None or not live.is_enabled or live.is_offscreen or live.is_password
                        or not live.rect.is_valid() or uia_tier0._normalize(live.name) != name
                        or (live.hwnd and live.hwnd != hwnd)
                        or uia_tier0._match(target, (live,)).status != "ok"):
                    status = "identity_mismatch"
                elif excluded(live):
                    status = "drifted"
                else:
                    return _Tier0Lookup("ok", deadline, generation, live, wall_deadline=wall_deadline)
            if status in {"disabled", "ambiguous"}:
                _invalidate_tier0(status)
                return finish(status)
            if status not in {"drifted", "missing", "renamed", "identity_mismatch"}:
                return finish(status)
            _invalidate_tier0(status)
            changed = True
            mismatch |= status in {"renamed", "identity_mismatch"}
        # Both attempts lost the target. Route the miss to a fresh OCR frame.
        return finish("miss" if status in {"drifted", "missing"} else status)

    async def verify_point(
        self, cand: uia_tier0.ControlCandidate, x: int, y: int, *, hwnd: int,
        pool: ThreadPoolExecutor, guard: _ClickGuard, deadline: float, generation: int,
    ) -> uia_tier0.RevalidateResult:
        result = await self._call(pool, guard, partial(
            self._get_provider().verify_point, cand, x, y, hwnd=hwnd,
            deadline=deadline, generation=generation,
        ), deadline)
        return result if result is not None else uia_tier0.RevalidateResult("cancelled")


@dataclass
class _Tier0Press:
    """Validate after focus, then again immediately before each physical press."""
    router: _Tier0Router
    lookup: _Tier0Lookup
    kernel: WindowsActionKernel
    guard: _ClickGuard
    current: Callable[[], bool]
    pool: ThreadPoolExecutor
    hwnd: int
    x: int
    y: int
    status: str = ""

    def ready(self) -> bool:
        if self.guard.stopped:
            return False
        if not self.current():
            self.guard.reason = "session_cancelled"
            return False
        if time.monotonic() >= self.lookup.deadline or time.perf_counter() >= self.lookup.wall_deadline:
            self.guard.reason = self.status = "timeout"
            return False
        return True

    def check_window(self) -> bool:
        if not self.ready():
            return False
        point = self.kernel.check_point(self.x, self.y, expected_hwnd=self.hwnd, allow_desktop=False)
        if point.uipi_blocked or point.info.get("uipi_blocked"):
            self.guard.reason = "uipi_blocked"
            self.status = "blocked_integrity"
            return False
        if not point.allowed:
            self.guard.reason = "occluded"
            self.status = "identity_mismatch"
            _invalidate_tier0(self.status)
            return False
        return self.ready()

    async def __call__(self) -> bool:
        if not self.check_window():
            return False
        target = self.lookup.candidate
        assert target is not None
        checked = await self.router.verify_point(
            target, self.x, self.y, hwnd=self.hwnd, pool=self.pool, guard=self.guard,
            deadline=self.lookup.deadline, generation=self.lookup.generation,
        )
        if self.guard.stopped or not self.current():
            self.guard.reason = self.guard.reason or "session_cancelled"
            return False
        if checked.status != "ok":
            self.status = checked.status
            if self.status in {"drifted", "missing", "renamed", "identity_mismatch", "occluded"}:
                self.status = "identity_mismatch"
            if self.status in {"identity_mismatch", "disabled", "ambiguous"}:
                _invalidate_tier0(self.status)
            self.guard.reason = "uipi_blocked" if self.status == "blocked_integrity" else self.status
            return False
        # The window can also change while ElementFromPointBuildCache is in flight.
        return self.check_window()


@dataclass
class _OutcomeGatePress:
    """A timed-out snapshot can still veto either press of an OCR click."""
    gate: uia_tier0.SnapshotOutcomeGate
    guard: _ClickGuard
    status: str = ""

    def __call__(self) -> bool:
        veto = self.gate.veto_status
        if veto is None:
            return True
        self.status = veto
        self.guard.reason = "uipi_blocked" if veto == "blocked_integrity" else veto
        return False


async def _post_click(executor, guard, x, y, button, count, *, validate_point=None):
    from .._win32 import get_double_click_interval_ms
    from ..act.events import OSEvent
    from ..capture.ocr_win import clear_ocr_cache

    wb = executor.backend
    if getattr(wb, "invalidates_on_release", False) is True:
        wb.killswitch = guard.switch
        wb.expected_hwnd = guard.target_hwnd or guard.initial_hwnd
    if guard.stopped:
        return False
    wb.post(OSEvent(kind="mouse_move", x=x, y=y))
    if await _async_interruptible_sleep(_delay("CLICK_MOVE", CLICK_MOVE_SETTLE_MS), guard):
        return False
    # Leave a distinct release interval even with the shortest double-click cadence.
    hold = _delay("CLICK_HOLD", 45 if count > 1 else CLICK_HOLD_MS)
    for index in range(count):
        if guard.stopped:
            return False
        if isinstance(validate_point, _OutcomeGatePress):
            # Keep the gate read after the last potentially blocking foreground probe.
            if not validate_point():
                return False
        elif validate_point is not None:
            valid = validate_point()
            if inspect.isawaitable(valid):
                valid = await valid
            if not valid or guard.stopped:
                return False
        executor.held.button = button
        try:
            wb.post(OSEvent(kind="mouse_down", x=x, y=y, button=button, reposition=False))
        except (InterruptedError, PermissionError) as exc:
            guard.reason = "uipi_blocked" if isinstance(exc, PermissionError) else str(exc) or "interrupted"
            executor.held.button = None
            return False
        try:
            if await _async_interruptible_sleep(hold, guard):
                return False
            wb.post(OSEvent(kind="mouse_up", x=x, y=y, button=button, reposition=False))
            executor.held.button = None
        finally:
            if executor.held.button or getattr(wb, "invalidates_on_release", False) is not True:
                clear_ocr_cache()
        if index + 1 < count:
            # The down-to-down budget includes the first press.
            delay = max(0.003, get_double_click_interval_ms() * 0.8 / 1000 - hold)
        else:
            delay = _delay("CLICK_POST", CLICK_POST_MS)
        if await _async_interruptible_sleep(delay, guard):
            return False
    return not guard.stopped


def _popup_target(kind, rect):
    from ..capture.backends import MSSBackend, make_backend
    from ..capture.icon_match import find_blank_edge, find_close_icon

    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    backend = make_backend("auto")
    try:
        frame = backend.grab_region(left, top, width, height, max(width, height))
    finally:
        if getattr(backend, "supports_wgc_frame", False) is True:
            backend.close()
        MSSBackend.close_current_thread_handle()
    if frame.size != (width, height):
        raise ValueError("抓屏尺寸与窗口不一致")
    if kind == "popup_edge":
        return find_blank_edge(frame, (left, top)), {}
    match = find_close_icon(frame, (left, top))
    if match is None:
        return None, {}
    return match.center, {"score": match.score, "bbox": match.bbox}


async def _run_popup(kind, guard, live, exclude_rect, result, aborted, annotate=None):
    from .._win32 import inspect_window_at
    from ..act.backend import make_input_backend
    from ..act.executor import Executor
    from ..capture.displays import cursor_position
    from ..capture.displays_win import popup_client_rect
    from ..capture.icon_match import MIN_CLIENT_HEIGHT, MIN_CLIENT_WIDTH
    from ..capture.ocr_win import invalidate_cache
    from ..clock import SessionClock

    info = guard.inspect()
    if guard.stopped or info.root_hwnd != guard.initial_hwnd:
        return aborted()
    if info.uipi_blocked:
        return result(False, "UIPI 拦截了前台窗口操作", uipi_blocked=True)
    if not info.hwnd or not info.safe:
        return result(False, "没有可安全操作的前台窗口", blocked=True)
    rect = popup_client_rect(info.root_hwnd)
    if not rect:
        return result(False, "前台窗口已最小化或没有可见客户区", blocked=True)
    prefix = "" if live else "[演练] "
    if kind == "safe_back":
        if live:
            backend = make_input_backend(live=True)
            backend.killswitch = guard.switch
            if guard.stopped:
                return aborted()
            backend.safe_back()
            invalidate_cache(reason="safe_back")
        return result(True, prefix + "安全返回（Esc）", instant=True, keys=["escape"])

    if rect[2] - rect[0] < MIN_CLIENT_WIDTH or rect[3] - rect[1] < MIN_CLIENT_HEIGHT:
        return result(False, "前台窗口过小，无法安全点击", status="too_small")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="popup")
    try:
        future = asyncio.get_running_loop().run_in_executor(pool, _popup_target, kind, rect)
        deadline = time.monotonic() + 2.0
        while not future.done():
            if guard.stopped:
                future.cancel()
                return aborted()
            if time.monotonic() >= deadline:
                future.cancel()
                return result(False, "弹窗定位超时，未点击", status="timeout")
            await asyncio.wait([future], timeout=0.015)
        point, meta = future.result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if guard.stopped:
        return aborted()
    if point is None:
        message = "未找到安全的边缘空白区" if kind == "popup_edge" else "未可靠识别关闭图标"
        return result(False, message + "，未点击", status="miss")
    x, y = point
    if exclude_rect and exclude_rect[0] <= x < exclude_rect[2] and exclude_rect[1] <= y < exclude_rect[3]:
        return result(False, "目标被 Freefall 遮挡，未点击", blocked=True, reason="occluded")
    if annotate:
        edge = kind == "popup_edge"
        bbox = (x-24, y-24, x+24, y+24) if edge else meta["bbox"]
        return annotate(bbox, "边缘空白处" if edge else "关闭图标", meta=meta)
    target = inspect_window_at(x, y)
    if target.get("uipi_blocked"):
        return result(False, "UIPI 拦截了点击", uipi_blocked=True)
    if target.get("hwnd") != info.root_hwnd or popup_client_rect(info.root_hwnd) != rect:
        return result(False, "窗口已移动或目标被遮挡，未点击", blocked=True,
                      reason="occluded" if target.get("hwnd") != info.root_hwnd else "window_changed")

    def still_on_target():
        cx, cy = cursor_position()
        under = inspect_window_at(cx, cy)
        if under.get("uipi_blocked"):
            guard.reason = "uipi_blocked"
        elif max(abs(cx - x), abs(cy - y)) > 6:
            guard.reason = "cursor_moved"
        elif under.get("hwnd") != info.root_hwnd:
            guard.reason = "occluded"
        elif popup_client_rect(info.root_hwnd) != rect:
            guard.reason = "window_changed"
        return not guard.reason

    if live:
        executor = Executor(make_input_backend(live=True), SessionClock(), guard.switch, live=True)
        try:
            if not await _post_click(executor, guard, x, y, "left", 1, validate_point=still_on_target):
                return aborted()
        finally:
            executor.release_all()
    return result(True, f"{prefix}点击 ({x}, {y})", instant=True, x=x, y=y, **meta)



_ANYWHERE_MIN_WIDTH = 120
_ANYWHERE_MIN_HEIGHT = 120
_ANYWHERE_CANDIDATES: tuple[tuple[float, float], ...] = (
    (0.50, 0.80),
    (0.50, 0.72),
    (0.50, 0.62),
    (0.22, 0.80),
    (0.78, 0.80),
    (0.22, 0.50),
    (0.78, 0.50),
)


def _click_anywhere_points(
    rect: tuple[int, int, int, int],
    exclude_rect: tuple[float, float, float, float] | None = None,
) -> list[tuple[int, int]]:
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if width < _ANYWHERE_MIN_WIDTH or height < _ANYWHERE_MIN_HEIGHT:
        return []
    min_x, max_x = left + 20, right - 21
    min_y, max_y = top + min(48, height // 3), bottom - 20
    if min_x > max_x or min_y > max_y:
        return []
    points: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for rx, ry in _ANYWHERE_CANDIDATES:
        x = max(min_x, min(max_x, left + round(width * rx)))
        y = max(min_y, min(max_y, top + round(height * ry)))
        if (x, y) in seen:
            continue
        seen.add((x, y))
        if exclude_rect and exclude_rect[0] <= x < exclude_rect[2] and exclude_rect[1] <= y < exclude_rect[3]:
            continue
        points.append((x, y))
    return points


async def _run_click_anywhere(guard, live, exclude_rect, result, aborted, annotate=None):
    from .._win32 import focus_window_at, inspect_ocr_target, inspect_window_at
    from ..act.backend import make_input_backend
    from ..act.executor import Executor
    from ..capture.displays import cursor_position
    from ..capture.displays_win import popup_client_rect
    from ..clock import SessionClock

    info = guard.inspect()
    if guard.stopped or (getattr(info, "root_hwnd", None) or info.hwnd) != guard.initial_hwnd:
        return aborted()
    if info.uipi_blocked:
        return result(False, "UIPI 拦截了前台窗口操作", uipi_blocked=True, ocr=False)

    behind_hud = WindowsActionKernel.is_self_window(info)
    if behind_hud:
        underlying = inspect_ocr_target()
        if not underlying:
            return result(False, "未检测到非 HUD 目标窗口，未点击", blocked=True, reason="no_target_window", ocr=False)
        info, _ = underlying
        if WindowsActionKernel.is_self_window(info):
            return result(False, "不能点击 Freefall 自身窗口", blocked=True, reason="self_process", ocr=False)
        if info.uipi_blocked:
            return result(False, "UIPI 拦截了前台窗口操作", uipi_blocked=True, ocr=False)

    classes = {getattr(info, "class_name", ""), getattr(info, "root_class_name", "")}
    if classes & _CONSOLE_WINDOW_CLASSES:
        return result(False, "已阻止在终端窗口执行盲点点击", blocked=True, reason="console_window", ocr=False)
    if not info.hwnd or not info.safe:
        return result(False, "没有可安全操作的前台窗口", blocked=True,
                      reason=getattr(info, "blocked_reason", None) or "unsafe_window", ocr=False)

    target_hwnd = info.root_hwnd or info.hwnd
    rect = popup_client_rect(target_hwnd)
    if not rect:
        return result(False, "前台窗口已最小化或没有可见客户区", blocked=True, ocr=False)
    if rect[2] - rect[0] < _ANYWHERE_MIN_WIDTH or rect[3] - rect[1] < _ANYWHERE_MIN_HEIGHT:
        return result(False, "前台窗口过小，无法安全点击", blocked=True, status="too_small", ocr=False)

    candidates = _click_anywhere_points(rect, exclude_rect)
    if not candidates:
        return result(False, "目标区域被 Freefall 遮挡，未点击", blocked=True, reason="occluded", ocr=False)

    if annotate:
        x, y = candidates[0]
        l, t, r, b = rect
        bbox = (max(l, x - 24), max(t, y - 24), min(r, x + 24), min(b, y + 24))
        return annotate(bbox, "任意安全区域", meta={"x": x, "y": y, "click_anywhere": True, "ocr": False})

    if not live:
        x, y = candidates[0]
        return result(True, f"[演练] 安全盲点 ({x}, {y})", instant=True,
                      x=x, y=y, click_anywhere=True, ocr=False)

    chosen: tuple[int, int] | None = None
    for cx, cy in candidates:
        if guard.stopped:
            return aborted()
        target_at = inspect_window_at(cx, cy)
        if target_at.get("uipi_blocked"):
            return result(False, "UIPI 拦截了点击", uipi_blocked=True, ocr=False)
        if target_at.get("self_window") or target_at.get("pid") == os.getpid():
            continue
        if target_at.get("overlay") or target_at.get("hwnd") != target_hwnd:
            return result(False, "目标位置被其他窗口遮挡，未点击", blocked=True, reason="occluded", ocr=False)
        chosen = (cx, cy)
        break
    if chosen is None:
        return result(False, "目标区域被 Freefall 遮挡，未点击", blocked=True, reason="occluded", ocr=False)

    x, y = chosen
    if popup_client_rect(target_hwnd) != rect:
        return result(False, "窗口已移动或缩放，未点击", blocked=True, reason="window_changed", ocr=False)
    if behind_hud:
        latest = inspect_ocr_target()
        if not latest or (latest[0].root_hwnd or latest[0].hwnd) != target_hwnd:
            return result(False, "目标窗口已变化，未点击", blocked=True, reason="window_changed", ocr=False)
        guard.allow_hwnd(target_hwnd)
        focused = focus_window_at(x, y)
        if focused and focused != target_hwnd:
            return result(False, "目标窗口已变化，未点击", blocked=True, reason="window_changed", ocr=False)
        if guard.stopped:
            return aborted()

    def still_on_target():
        cx, cy = cursor_position()
        under = inspect_window_at(cx, cy)
        if under.get("uipi_blocked"):
            guard.reason = "uipi_blocked"
        elif max(abs(cx - x), abs(cy - y)) > 6:
            guard.reason = "cursor_moved"
        elif (
            under.get("self_window")
            or under.get("pid") == os.getpid()
            or under.get("overlay")
            or under.get("hwnd") != target_hwnd
        ):
            guard.reason = "occluded"
        elif popup_client_rect(target_hwnd) != rect:
            guard.reason = "window_changed"
        return not guard.reason

    executor = Executor(make_input_backend(live=True), SessionClock(), guard.switch, live=True)
    try:
        if not await _post_click(executor, guard, x, y, "left", 1, validate_point=still_on_target):
            return aborted()
    finally:
        executor.release_all()
    return result(True, f"已安全盲点 ({x}, {y})", instant=True,
                  x=x, y=y, click_anywhere=True, ocr=False)


_COMMON_WIN_FOLDERS: dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "下载": Path.home() / "Downloads",
    "desktop": Path.home() / "Desktop",
    "桌面": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "文档": Path.home() / "Documents",
    "pictures": Path.home() / "Pictures",
    "图片": Path.home() / "Pictures",
    "home": Path.home(),
}

_SAFE_WIN_APPS: dict[str, list[str]] = {
    "notepad": ["notepad.exe"],
    "记事本": ["notepad.exe"],
    "calculator": ["calc.exe"],
    "计算器": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "文件资源管理器": ["explorer.exe"],
    "paint": ["mspaint.exe"],
    "画图": ["mspaint.exe"],
    "edge": ["msedge.exe"],
    "microsoft edge": ["msedge.exe"],
    "浏览器": ["msedge.exe"],
    "chrome": ["chrome.exe"],
    "google chrome": ["chrome.exe"],
    "谷歌浏览器": ["chrome.exe"],
    "terminal": ["wt.exe"],
    "windows terminal": ["wt.exe"],
    "终端": ["wt.exe"],
    "powershell": ["powershell.exe"],
    "cmd": ["cmd.exe"],
    "命令提示符": ["cmd.exe"],
    "任务管理器": ["taskmgr.exe"],
    "task manager": ["taskmgr.exe"],
    "vscode": ["code.cmd"],
    "visual studio code": ["code.cmd"],
}

_WIN_URI_TARGETS: dict[str, str] = {
    "设置": "ms-settings:",
    "系统设置": "ms-settings:",
    "settings": "ms-settings:",
    "蓝牙": "ms-settings:bluetooth",
    "网络设置": "ms-settings:network",
    "显示设置": "ms-settings:display",
    "声音设置": "ms-settings:sound",
}

_APP_ALIASES: dict[str, list[str]] = {
    "反重力": ["Antigravity"],
    "antigravity": ["Antigravity"],
    "codex": ["Codex"],
    "微信": ["微信", "WeChat", "Weixin"],
    "wechat": ["WeChat", "微信", "Weixin"],
    "qq": ["QQ", "腾讯QQ"],
    "网易云": ["网易云音乐", "CloudMusic"],
    "网易云音乐": ["网易云音乐", "CloudMusic"],
    "飞书": ["飞书", "Feishu", "Lark"],
    "钉钉": ["钉钉", "DingTalk"],
    "浏览器": ["Microsoft Edge", "Google Chrome", "Edge", "Chrome"],
    "谷歌浏览器": ["Google Chrome", "Chrome"],
    "音乐": ["网易云音乐", "QQ音乐", "Spotify", "Music"],
    "b站": ["哔哩哔哩", "bilibili"],
    "哔哩哔哩": ["哔哩哔哩", "bilibili"],
    "word": ["Word"],
    "excel": ["Excel"],
    "ppt": ["PowerPoint"],
    "steam": ["Steam"],
}


_WEB_SHORTCUTS: dict[str, str] = {
    "b站": "https://www.bilibili.com",
    "哔哩哔哩": "https://www.bilibili.com",
    "bilibili": "https://www.bilibili.com",
    "百度": "https://www.baidu.com",
    "知乎": "https://www.zhihu.com",
    "github": "https://github.com",
    "youtube": "https://www.youtube.com",
    "油管": "https://www.youtube.com",
    "google": "https://www.google.com",
    "谷歌": "https://www.google.com",
    "deepseek": "https://chat.deepseek.com",
    "小红书": "https://www.xiaohongshu.com",
    "抖音": "https://www.douyin.com",
    "微博": "https://weibo.com",
}


def _find_start_menu_shortcut(terms: list[str]) -> Path | None:
    """Safely locate an installed app shortcut (.lnk/.url) from Desktop and Start Menu.

    Supports exact, prefix, substring, and voice-typo fuzzy matching (e.g.
    "明日子方舟" -> "明日方舟.lnk"); uninstall shortcuts are always skipped.
    """
    if sys.platform != "win32":
        return None
    roots: list[Path] = [Path.home() / "Desktop"]
    public_desktop = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop"
    if public_desktop.is_dir():
        roots.append(public_desktop)
    appdata = os.environ.get("APPDATA")
    progdata = os.environ.get("PROGRAMDATA")
    if appdata:
        roots.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    if progdata:
        roots.append(Path(progdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")

    lowers = [t.lower().strip() for t in terms if t and t.strip()]
    exact_match: Path | None = None
    prefix_match: Path | None = None
    partial_match: Path | None = None
    best_fuzzy: tuple[float, Path | None] = (0.0, None)
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for pattern in ("*.lnk", "*.url"):
                for lnk in root.rglob(pattern):
                    stem = lnk.stem.lower()
                    if any(bad in stem for bad in ("卸载", "uninstall", "remove", "repair", "修复")):
                        continue
                    if any(stem == t for t in lowers):
                        exact_match = lnk
                        break
                    if prefix_match is None and any(stem.startswith(t) for t in lowers):
                        prefix_match = lnk
                    if partial_match is None and any(t in stem for t in lowers):
                        partial_match = lnk
                    # Voice-dictation typo resilience (e.g. "明日子方舟" -> "明日方舟")
                    for t in lowers:
                        if len(t) >= 2 and len(stem) >= 2:
                            score = difflib.SequenceMatcher(None, t, stem).ratio()
                            if score > best_fuzzy[0]:
                                best_fuzzy = (score, lnk)
                if exact_match is not None:
                    break
        except OSError:
            continue
        if exact_match is not None:
            break
    if exact_match:
        return exact_match
    if prefix_match:
        return prefix_match
    if partial_match:
        return partial_match
    if best_fuzzy[0] >= 0.68 and best_fuzzy[1] is not None:
        return best_fuzzy[1]
    return None


@dataclass
class AgentResult:
    target: str
    ok: bool
    output: str = ""
    error: str | None = None
    channel: str = ""
    model: str = ""
    duration_sec: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "ok": self.ok,
            "channel": self.channel,
            "model": self.model,
            "duration_sec": self.duration_sec,
            "output": self.output,
            "error": self.error,
            "meta": self.meta,
        }


# ------------------------------------------------------------------ Win32 UI helpers
def list_visible_windows() -> list[tuple[int, str]]:
    """Return [(hwnd, title), ...] for visible top-level Windows."""
    from .._win32 import is_overlay_window
    if sys.platform != "win32":
        return []
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    found: list[tuple[int, str]] = []

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid():
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0 or is_overlay_window(user32, hwnd):
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if title:
            found.append((int(hwnd), title))
        return True

    cb = EnumWindowsProc(_cb)
    user32.EnumWindows(cb, 0)
    return found


def focus_window_by_title(keywords: list[str] | str) -> tuple[bool, str]:
    """Bring the first visible window whose title contains any keyword to the foreground."""
    if sys.platform != "win32":
        return False, "Window focus requires Windows"
    if isinstance(keywords, str):
        keywords = [keywords]
    lowers = [k.lower() for k in keywords if k]
    for hwnd, title in list_visible_windows():
        if any(k in title.lower() for k in lowers):
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            SW_RESTORE = 9
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            # AttachThreadInput workaround isn't always needed; try SetForegroundWindow cleanly.
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.SetForegroundWindow(hwnd)
            return True, title
    return False, f"未找到标题包含 {keywords} 的运行中窗口"


def set_windows_clipboard(text: str) -> bool:
    """Write UTF-16 text to Windows clipboard safely via ctypes."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    data = (text + "\0").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    hmem = None
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        hmem = None  # owned by clipboard now
        return True
    finally:
        user32.CloseClipboard()
        if hmem:
            kernel32.GlobalFree(hmem)


def trigger_windows_voice_typing() -> bool:
    """Press Win+H (tagged with OUR_TAG) to open Windows native Chinese/English voice dictation."""
    if sys.platform != "win32":
        return False
    from ..act.events import OSEvent
    from ..act.windows import WindowsBackend

    backend = WindowsBackend()
    for ev in (
        OSEvent(kind="key_down", key="cmd"),
        OSEvent(kind="key_down", key="h"),
        OSEvent(kind="key_up", key="h"),
        OSEvent(kind="key_up", key="cmd"),
    ):
        backend.post(ev)
    return True


def _open_drive(drive: str, live: bool) -> tuple[bool, str]:
    path = f"{drive}:\\"
    if not os.path.isdir(path):
        return False, f"盘符 {path} 不存在"
    if not live:
        return True, f"[演练] 将打开 {path}"
    try:
        os.startfile(path)
        return True, f"已打开 {path}"
    except OSError as exc:
        return False, f"无法打开 {path} {exc}"


def _open_shortcut(match):
    try:
        os.startfile(match.path)
        return True, f"Opened shortcut: {Path(match.path).name} ({match.canonical_name})"
    except OSError as exc:
        return False, f"无法打开快捷方式 {match.path} {exc}"


def open_windows_target(name: str) -> tuple[bool, str]:
    """Safely open a known folder, URI, Start Menu shortcut, or allowlisted Windows app."""
    if sys.platform != "win32":
        return False, "open_windows_target is Windows-only"
    clean = name.strip().strip('"').strip("'")
    if not clean:
        return False, "empty open target"
    key = clean.lower()

    if drive := instant.extract_drive_letter(clean):
        return _open_drive(drive, True)

    if key in {"此电脑", "我的电脑"}:
        try:
            subprocess.Popen(["explorer.exe", "shell:MyComputerFolder"], stdin=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            return True, "打开此电脑"
        except OSError as exc:
            return False, f"无法打开此电脑 {exc}"

    # 1. Known user folders
    if key in _COMMON_WIN_FOLDERS:
        folder = _COMMON_WIN_FOLDERS[key]
        if folder.exists():
            os.startfile(str(folder))  # type: ignore[attr-defined]
            return True, f"Opened folder {folder}"

    # 2. Windows Settings URIs (e.g. 设置 / 蓝牙)
    if key in _WIN_URI_TARGETS:
        os.startfile(_WIN_URI_TARGETS[key])  # type: ignore[attr-defined]
        return True, f"Opened {_WIN_URI_TARGETS[key]}"

    # Existing absolute path to folder
    p = Path(clean).expanduser()
    if p.is_absolute() and p.is_dir():
        os.startfile(str(p))  # type: ignore[attr-defined]
        return True, f"Opened folder {p}"

    match = resolve_app_target(clean)
    if match and match.path and os.path.isfile(match.path):
        return _open_shortcut(match)

    # 3. Focus already-running window (Antigravity, Codex, WeChat, etc.)
    aliases = _APP_ALIASES.get(key, [clean])
    focused, title = focus_window_by_title(aliases)
    if focused:
        return True, f"Focused window: {title}"

    # 4. Allowlisted system app launch
    if key in _SAFE_WIN_APPS:
        try:
            subprocess.Popen(_SAFE_WIN_APPS[key], stdin=subprocess.DEVNULL)
            return True, f"Launched {clean}"
        except OSError as exc:
            return False, f"Failed to launch {clean}: {exc}"

    # 5. Installed Windows Start Menu / Desktop .lnk shortcut
    shortcut = _find_start_menu_shortcut(aliases)
    if shortcut is not None:
        try:
            os.startfile(str(shortcut))  # type: ignore[attr-defined]
            return True, f"Opened shortcut: {shortcut.name}"
        except OSError as exc:
            return False, f"Failed to open {shortcut.name}: {exc}"

    # 6. Common Chinese/global website shortcuts (if no local desktop app matched)
    if key in _WEB_SHORTCUTS:
        os.startfile(_WEB_SHORTCUTS[key])  # type: ignore[attr-defined]
        return True, f"Opened web: {_WEB_SHORTCUTS[key]}"

    return False, f"Unsupported or not-installed Windows target: {clean!r}"


# ------------------------------------------------------------------ Routing
_SCREEN_PATTERNS = re.compile(
    r"(指给我看|引导我|引导模式|指一下|带我点|教我点|关闭|关掉|退出当前窗口|最小化|最大化|缩小窗口|放大窗口|进入|选中|打开|启动|开启|切到|切换到|点击|点一下|帮我点|双击|右键|滚屏|向下滚|向上滚|往下滚|往上滚|滚动|截屏|看屏幕|屏幕上|"
    r"回到桌面|返回桌面|显示桌面|放大|缩小|静音|音量|下一个标签|上一个标签|刷新|"
    r"click|scroll|double click|drag|press\s+\w+|open\s+)",
    re.IGNORECASE,
)
_ANTIGRAVITY_PATTERNS = re.compile(r"(反重力|antigravity|agy|新建对话|主控协调)", re.IGNORECASE)
_DEEPSEEK_PATTERNS = re.compile(
    r"(deepseek|深度思考|推演|复盘|翻译|润色|总结|提炼|数学|证明|文案)", re.IGNORECASE
)
_CODEX_PATTERNS = re.compile(
    r"(codex|写代码|重构|修\s*bug|debug|代码审查|review|脚本|单测|pytest|git)", re.IGNORECASE
)


def classify_target(task: str, *, has_active_goal: bool = False, default_chat: str = "deepseek") -> str:
    """Route explicit requests before falling back to the configured chat provider."""
    text = task.strip()
    chat = "deepseek" if "deepseek" in text.casefold() else default_chat
    if _ANTIGRAVITY_PATTERNS.search(text):
        return "antigravity"
    if instant.is_continuation(text):
        if _CODEX_PATTERNS.search(text):
            return "codex"
        if _DEEPSEEK_PATTERNS.search(text):
            return chat
    if (_SCREEN_PATTERNS.search(text) or instant.match(text) is not None
            or instant.needs_text_plan(text, has_active_goal=has_active_goal) or instant.is_session_cancel(text)):
        return "screen"
    if _CODEX_PATTERNS.search(text):
        return "codex"
    return chat


# ------------------------------------------------------------------ Controller
def _explorer_matches(view, goal, *, resume=False):
    """Keep every duplicate unless exactly one name is in the main pane."""
    from ..capture.ocr_win import explorer_label_boxes

    matches = explorer_label_boxes(view.boxes, goal, allow_fuzzy=resume)
    if len(matches) > 1:
        left, _, right, _ = view.rect
        # Absolute desktop pixels. The navigation pane stops growing on wide windows.
        divider = left + min(260, 0.22 * (right - left))
        main = [box for box in matches if (box.bbox[0] + box.bbox[2]) / 2 > divider]
        if len(main) == 1:
            return main
    return matches


class TriAgentController:
    """Controls local Codex CLI, Antigravity, and DeepSeek API from Freefall Windows."""

    def __init__(self, config: Config | None = None, workspace: str | None = None, *,
                 memory_ttl_s: float = 60.0, max_steps: int = 3):
        self.config = config or load_config()
        self.kernel = WindowsActionKernel(self.config)
        self._tier0 = _Tier0Router(self.config)
        self.memory = SessionMemory(memory_ttl_s)
        self.max_steps = max(1, int(max_steps))
        clean_ws = (workspace or "").strip().strip('"').strip("'")
        self.workspace = str(Path(clean_ws).resolve()) if clean_ws else os.getcwd()

    # ---- Health / status ----
    def status(self) -> dict[str, Any]:
        codex_bin = chatgpt.find_codex(self.config)
        codex_login = chatgpt.login_status(codex_bin) if codex_bin else "missing"

        ds_src = self.config.api_key_source("deepseek")
        ds_url = self.config.base_url("deepseek")

        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        ls_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        agy_windows = [t for _, t in list_visible_windows() if "antigravity" in t.lower()]

        from . import text_planner

        planner, legacy = text_planner.resolve_planner_spec(self.config)
        sources = {p.id: self.config.api_key_source(p.id) for p in presets.list_presets(include_chatgpt=False)}

        def role(spec, *, vision=False, slow=False):
            vendor = split_spec(spec)[0] if spec else ""
            preset = presets.resolve_preset(vendor)
            source = sources.get(preset.id) if preset else None
            if slow and os.getenv("FREEFALL_SLOW_API_KEY", "").strip():
                source = "FREEFALL_SLOW_API_KEY"
            local = bool(preset and not preset.requires_key)
            ready = bool(preset and (local or source) and (not vision or preset.supports_images))
            if preset and preset.id == "chatgpt":
                ready = bool(codex_bin and codex_login == "chatgpt")
            return {"spec": spec, "ready": ready, "key_source": source, "local": local}

        return {
            "planner": role(planner, slow=legacy),
            "vision": role(self.config.vision_provider, vision=True),
            "chat": role(self.config.chat_provider or "deepseek:deepseek-chat"),
            "configured_vendors": [v for v, source in sources.items() if source],
            "codex": {
                "ready": bool(codex_bin and codex_login == "chatgpt"),
                "binary": codex_bin,
                "login_status": codex_login,
            },
            "deepseek": {
                "ready": bool(ds_src),
                "key_source": ds_src,
                "base_url": ds_url,
            },
            "antigravity": {
                "ready": bool((ls_addr and ls_token) or agy_windows),
                "api_connected": bool(ls_addr and ls_token),
                "ls_address": ls_addr or None,
                "desktop_windows": agy_windows[:3],
            },
        }

    # ---- 1. Local Codex CLI ----
    def run_codex(
        self,
        prompt: str,
        *,
        cwd: str | None = None,
        sandbox: str = "read-only",
        model: str | None = None,
        effort: str = "medium",
        timeout: int = 240,
    ) -> AgentResult:
        started = time.perf_counter()
        codex_bin = chatgpt.find_codex(self.config)
        if not codex_bin:
            return AgentResult(
                target="codex",
                ok=False,
                channel="codex-cli",
                error=chatgpt.ownership_issue() or chatgpt.INSTALL_HINT,
                duration_sec=round(time.perf_counter() - started, 2),
            )
        clean_cwd = (cwd or self.workspace or "").strip().strip('"').strip("'")
        work_dir = str(Path(clean_cwd).expanduser().resolve()) if clean_cwd else os.getcwd()
        headless_notice = (
            "[Headless Subtask Notice] You are invoked non-interactively by Freefall Windows "
            "in ephemeral mode. Do NOT search `.codex/sessions` or run `chat-backup` / create `聊天备份/` "
            "directories. Complete only the requested task in the target workspace and return a concise report.\n\n"
        )
        env = chatgpt.child_env(codex_bin)
        env["NO_COLOR"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        fd, out_path = tempfile.mkstemp(prefix="freefall_codex_", suffix=".md")
        os.close(fd)
        try:
            cmd = [
                codex_bin,
                "exec",
                "--color",
                "never",
                "--skip-git-repo-check",
                "--ephemeral",
                "-c",
                'approval_policy="never"',
                "--sandbox",
                sandbox,
                "--cd",
                work_dir,
                "-c",
                f"model_reasoning_effort={effort}",
            ]
            if model:
                cmd.extend(["--model", model])
            cmd.extend(["--output-last-message", out_path, "-"])

            proc = subprocess.run(
                cmd,
                input=headless_notice + prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            last_msg = Path(out_path).read_text(encoding="utf-8", errors="replace").strip() if Path(out_path).is_file() else ""
            output = last_msg or (proc.stdout or "").strip()
            ok = proc.returncode == 0 and bool(output)
            err = None if ok else ((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-1200:])
            return AgentResult(
                target="codex",
                ok=ok,
                channel="codex-cli",
                model=model or "codex-default",
                output=output,
                error=err,
                duration_sec=round(time.perf_counter() - started, 2),
                meta={"cwd": work_dir, "sandbox": sandbox, "exit_code": proc.returncode},
            )
        except subprocess.TimeoutExpired:
            return AgentResult(
                target="codex",
                ok=False,
                channel="codex-cli",
                model=model or "codex-default",
                error=f"Codex timed out after {timeout}s",
                duration_sec=round(time.perf_counter() - started, 2),
            )
        except Exception as exc:
            return AgentResult(
                target="codex",
                ok=False,
                channel="codex-cli",
                error=str(exc),
                duration_sec=round(time.perf_counter() - started, 2),
            )
        finally:
            try:
                Path(out_path).unlink(missing_ok=True)
            except OSError:
                pass

    # ---- 2. Chat providers ----
    def run_llm(self, prompt: str, *, provider_spec: str | None = None, system: str | None = None,
                timeout: float = 60.0, voice_input: bool = False) -> AgentResult:
        started = time.monotonic()
        spec = provider_spec or self.config.chat_provider or self.config.planner_provider or "deepseek:deepseek-chat"
        if voice_input:
            system = _voice_system(system)
        messages = [Message("system", system)] if system else []
        messages.append(Message("user", prompt))
        try:
            res = asyncio.run(structured.complete_text(spec, self.config, messages,
                                                       max_tokens=1024, timeout_s=timeout))
            return AgentResult(target="llm", ok=True, channel=f"llm-{res.provider_id}", model=res.model,
                               output=res.text, duration_sec=round(time.monotonic() - started, 3),
                               meta={"usage": res.usage, "provider": res.provider_id})
        except Exception as exc:
            return AgentResult(target="llm", ok=False, error=redact(str(exc)),
                               duration_sec=round(time.monotonic() - started, 3))

    def run_deepseek(
        self,
        prompt: str,
        *,
        model: str = "deepseek-chat",
        system: str | None = None,
        timeout: int = 120,
        voice_input: bool = False,
    ) -> AgentResult:
        started = time.perf_counter()
        api_key = self.config.api_key("deepseek")
        if not api_key:
            return AgentResult(
                target="deepseek",
                ok=False,
                channel="deepseek-api",
                model=model,
                error="DEEPSEEK_API_KEY 未配置。请运行 `setx DEEPSEEK_API_KEY sk-...` 或写入 ~/.gemini/config/deepseek.env。",
                duration_sec=round(time.perf_counter() - started, 2),
            )
        base_url = self.config.base_url("deepseek").rstrip("/")
        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

        if voice_input:
            system = _voice_system(system)
        messages = [{"role": "system", "content": system}] if system else []
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {"model": model, "messages": messages, "stream": False}
        if "reasoner" not in model.lower():
            payload["temperature"] = 0.3

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "freefall-windows/0.1",
        }
        is_official = "api.deepseek.com" in endpoint.lower()
        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        sys_opener = urllib.request.build_opener()
        openers = [direct_opener, sys_opener] if (is_official and urllib.request.getproxies()) else [direct_opener] if is_official else [sys_opener, direct_opener]

        last_err: str | None = None
        for opener in openers:
            req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
            try:
                with opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                content = (msg.get("content") or "").strip()
                reasoning = (msg.get("reasoning_content") or "").strip()
                usage = data.get("usage") or {}
                return AgentResult(
                    target="deepseek",
                    ok=bool(content),
                    channel="deepseek-api",
                    model=data.get("model") or model,
                    output=content,
                    error=None if content else "DeepSeek 返回空响应",
                    duration_sec=round(time.perf_counter() - started, 2),
                    meta={"usage": usage, "has_reasoning": bool(reasoning)},
                )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
                return AgentResult(
                    target="deepseek",
                    ok=False,
                    channel="deepseek-api",
                    model=model,
                    error=f"HTTP {exc.code}: {err_body}",
                    duration_sec=round(time.perf_counter() - started, 2),
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = str(exc)
                continue

        return AgentResult(
            target="deepseek",
            ok=False,
            channel="deepseek-api",
            model=model,
            error=f"网络错误: {last_err}",
            duration_sec=round(time.perf_counter() - started, 2),
        )

    # ---- 3. Antigravity (反重力) ----
    def run_antigravity(
        self,
        prompt: str,
        *,
        title: str | None = None,
        model: str = "flash",
        auto_send_ui: bool = False,
        timeout: int = 15,
    ) -> AgentResult:
        """Control Antigravity via official ConversationService API or Windows desktop handoff."""
        started = time.perf_counter()
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

        # Channel 1: Official local ConversationService HTTP+JSON API
        if ls_addr and csrf:
            url = f"http://{ls_addr}/product.v1.ConversationService/CreateConversation"
            req_body: dict[str, Any] = {
                "title": (title or f"Freefall: {prompt[:28]}").strip(),
                "model": model,
                "tags": ["freefall-windows"],
                "prompt": [{"text": prompt}],
            }
            if project_id:
                req_body["projectId"] = project_id
            headers = {
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            }
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                url,
                data=json.dumps(req_body, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                conv = data.get("conversation") or {}
                conv_id = conv.get("id", "")
                run_state = (conv.get("state") or {}).get("runState", "")
                return AgentResult(
                    target="antigravity",
                    ok=bool(conv_id),
                    channel="antigravity-api",
                    model=model,
                    output=f"已在反重力（Antigravity）创建并派发新对话。\n对话 ID: {conv_id}\n状态: {run_state or '已提交'}",
                    duration_sec=round(time.perf_counter() - started, 2),
                    meta={"conversation_id": conv_id, "run_state": run_state},
                )
            except Exception as exc:
                api_err = str(exc)
        else:
            api_err = "未检测到 ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN，切换桌面窗口控制通道"

        # Channel 2: Native Windows desktop handoff (focus Antigravity window + clipboard)
        if sys.platform == "win32":
            copied = set_windows_clipboard(prompt)
            focused, info = focus_window_by_title(["Antigravity"])
            if focused:
                sent_note = "已聚焦反重力窗口并将指令写入剪贴板（按 Ctrl+V 即可发送）。"
                if auto_send_ui and copied:
                    from ..act.events import OSEvent
                    from ..act.windows import WindowsBackend

                    time.sleep(0.18)
                    wb = WindowsBackend()
                    for ev in (
                        OSEvent(kind="key_down", key="control"),
                        OSEvent(kind="key_down", key="v"),
                        OSEvent(kind="key_up", key="v"),
                        OSEvent(kind="key_up", key="control"),
                        OSEvent(kind="sleep", ms=80),
                        OSEvent(kind="key_down", key="return"),
                        OSEvent(kind="key_up", key="return"),
                    ):
                        wb.post(ev)
                    sent_note = f"已聚焦反重力窗口（{info}）并自动粘贴发送指令。"
                return AgentResult(
                    target="antigravity",
                    ok=True,
                    channel="antigravity-desktop",
                    model="antigravity-ui",
                    output=sent_note,
                    duration_sec=round(time.perf_counter() - started, 2),
                    meta={"window": info, "clipboard": copied, "auto_sent": auto_send_ui, "api_note": api_err},
                )
            return AgentResult(
                target="antigravity",
                ok=False,
                channel="antigravity-desktop",
                error=f"{api_err}；且未找到运行中的 Antigravity 桌面窗口（{info}）。",
                duration_sec=round(time.perf_counter() - started, 2),
            )

        return AgentResult(
            target="antigravity",
            ok=False,
            channel="antigravity-api",
            error=api_err,
            duration_sec=round(time.perf_counter() - started, 2),
        )

    def list_antigravity_conversations(self, page_size: int = 10) -> list[dict[str, Any]]:
        """List recent Antigravity conversations when ConversationService API is available."""
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not (ls_addr and csrf):
            return []
        url = f"http://{ls_addr}/product.v1.ConversationService/ListConversations"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        }
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            url,
            data=json.dumps({"pageSize": page_size, "includeArchived": False}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with opener.open(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data.get("conversations") or []
        except Exception:
            return []

    def cancel_session(self):
        from ..capture.ocr_win import cancel_prefetch

        self.memory.clear()
        cancel_prefetch()
        self._tier0.cancel()

    def _annotate(self, on_guide, bbox, label, action="click", meta=None):
        verb = {"click": "点击", "double_click": "双击", "right_click": "右键点击"}[action]
        hint = f"{verb}「{label}」"
        ann = GuideAnnotation(tuple(bbox), hint, self.config.guide_duration_s, action=action)
        if on_guide:
            on_guide(ann)
        data = dict(meta or {})
        x = data.setdefault("x", (bbox[0] + bbox[2]) // 2)
        y = data.setdefault("y", (bbox[1] + bbox[3]) // 2)
        return AgentResult("screen", True, channel="guide-overlay", model="windows-ocr (zh-CN)",
                           output=f"[引导] {hint} @ ({x}, {y})",
                           meta={**data, "guide": True, "acted": False, "bbox": ann.bbox,
                                 "hint": hint, "duration_s": ann.duration_s})

    @staticmethod
    def _guide_only():
        return AgentResult("screen", True, channel="guide-only", model="instant",
                           output="[引导] 只指路，请手动操作，或说“指给我看”加屏幕上的文字。",
                           meta={"guide": True, "acted": False, "blocked_by_guide": True})

    async def _run_text(self, task, epoch, live, switch, voice_cancelled, exclude_rect, drive=None,
                        directory=None, on_log=None, find_target=None, *, guide=False, on_guide=None):
        guide = guide or self.config.mode == "guide"
        if guide:
            live = False
            if drive or directory:
                return self._guide_only()
        import httpx
        from ..capture.ocr_win import invalidate_cache
        from . import text_planner as planner

        started = time.monotonic()
        history = self.memory.snapshot()
        goal = history[-1].active_goal if history else ""
        resume = bool((drive or directory) and goal and self.memory.pending_open == goal)
        search = re.match(r"^(?:搜索|查找|找一下|寻找|找找|找到|搜一下|找)(.+)", instant._clean(task))
        if search:
            goal = search[1].removesuffix("文件夹")
        local_find = find_target is not None
        if local_find:
            from .._win32 import inspect_ocr_target

            goal, info, underlying = find_target
        local = resume or local_find
        model = "windows-ocr" if local else ""
        actions = []
        title = ""
        monitor = None

        def stopped():
            return (switch.stopped or not self.memory.current(epoch) or (voice_cancelled and voice_cancelled())
                    or (resume and self.memory.pending_open != goal))

        def remember():
            self.memory.record(task[:512], " → ".join(actions), goal, title, epoch=epoch)

        def finish(status, message, **meta):
            ok = status in {"done", "preview", "pending"}
            if status == "done":
                self.memory.clear(epoch=epoch)
            elif not resume and actions and live and status in {"pending", "max_steps"}:
                remember()
            return AgentResult(target="screen", channel="local-resume" if local else "slow-text",
                               model=model, ok=ok,
                               output=message if ok else "", error=None if ok else message,
                               duration_sec=round(time.monotonic() - started, 3),
                               meta={"status": status, "steps": len(actions), **meta,
                                     **({"guide": True, "acted": False} if guide else {})})

        def remember_find_miss(*, timed_out=False):
            if stopped():
                raise InterruptedError
            self.memory.record(task[:256], "open_miss", goal, info.title, epoch=epoch)
            return finish("miss", f"未找到「{goal}」，切换目录后将继续查找。",
                          active_goal=goal, timed_out=timed_out, ocr=True,
                          ocr_ms=(time.monotonic() - started) * 1000)

        async def observe():
            if stopped():
                raise InterruptedError
            if actions and await _async_interruptible_sleep(0.18, switch):
                raise InterruptedError
            return await planner.bounded(
                lambda: planner.observe(
                    not actions, exclude_rect,
                    local_only=local, rapid_fallback=local_find, allow_desktop=not local,
                ),
                stopped, 2.95)

        try:
            request_options = {}
            if not local:
                try:
                    model = planner.model_name(self.config)
                except TypeError:
                    model = planner.model_name()
                if not planner.has_credentials(self.config):
                    return finish("unconfigured", "未配置纯文本模型密钥，请检查规划服务配置。")
                if self.config.planner_provider:
                    request_options["provider_spec"] = self.config.planner_provider
            if live:
                monitor, error = self.kernel.start_live_monitor(switch, on_kill=self.cancel_session)
                if error:
                    return finish("blocked", "Esc×2 急停监听不可用，未执行。")
            if stopped():
                raise InterruptedError
            if drive or directory:
                def destination(cls, title):
                    if cls not in planner.EXPLORER:
                        return False
                    if drive:
                        return bool(re.search(rf"(?i)(?<![a-z]){drive}\s*[:：盘]", title))
                    name = Path(directory).name or directory
                    return title.removesuffix(" - 文件资源管理器").removesuffix(" - File Explorer").casefold() in {
                        name.casefold(), directory.casefold()}

                if drive:
                    ok, message = _open_drive(drive, live)
                    if not ok or not live:
                        return finish("preview" if ok else "unavailable", message)
                    invalidate_cache(reason="drive")
                actions.append(f"打开 {drive} 盘" if drive else f"进入 {directory}")
                if resume and len(actions) >= self.max_steps:
                    return finish("max_steps", "已达到步骤上限，未继续点击。")
                # Explorer may activate asynchronously. Never plan against the old window.
                deadline = time.monotonic() + 1.5
                while True:
                    if stopped():
                        raise InterruptedError
                    try:
                        _, title, _, cls = planner.foreground()
                        if destination(cls, title):
                            break
                    except planner.UnsafeWindow:
                        pass
                    if time.monotonic() >= deadline:
                        return finish("pending", "已请求打开目录，尚未确认目标窗口，未继续点击。")
                    await asyncio.sleep(0.04)
            if local_find:
                if info.uipi_blocked:
                    raise PermissionError
                if not info.safe:
                    raise planner.UnsafeWindow
                try:
                    if underlying:
                        # A background window can supply a miss, never authorize a click.
                        from ..capture.ocr_win import observe_window_boxes

                        rect = underlying[1]
                        boxes = await planner.bounded(
                            lambda: observe_window_boxes(info.root_hwnd, rect, use_prefetch=False,
                                                         exclude_rect=exclude_rect, raw_words=True, rapid_fallback=True),
                            stopped, 2.95)
                        view = planner.Observation(info.root_hwnd, info.title, rect, tuple(boxes), info.root_class_name)
                    else:
                        view = await observe()
                except TimeoutError:
                    if stopped():
                        raise InterruptedError
                    if underlying:
                        if inspect_ocr_target() != underlying:
                            raise planner.UnsafeWindow
                    elif planner.foreground()[0] != info.root_hwnd:
                        raise planner.UnsafeWindow
                    return remember_find_miss(timed_out=True)
                if underlying and inspect_ocr_target() != underlying:
                    raise planner.UnsafeWindow
            else:
                view = await observe()
            title = view.title
            if (drive or directory) and not destination(view.window_class, title):
                raise planner.UnsafeWindow
            if local:
                if local_find and (view.window_class not in planner.EXPLORER or view.hwnd != info.root_hwnd):
                    raise planner.UnsafeWindow
                for attempt in range(6 if resume else 1):
                    if attempt:
                        invalidate_cache(reason="resume_retry")
                        view = await observe()
                        title = view.title
                        if not destination(view.window_class, title):
                            raise planner.UnsafeWindow
                    matches = _explorer_matches(view, goal, resume=resume)
                    if on_log:
                        on_log(f"local-resume 第{attempt + 1}轮 rect={view.rect} "
                               f"boxes={len(view.boxes)} matches={len(matches)}")
                    if matches or stopped():
                        break
                if stopped():
                    raise InterruptedError
                if local_find and not matches:
                    if not underlying:
                        planner.verify(view)
                    return remember_find_miss()
                if len(matches) != 1:
                    if local_find:
                        self.memory.clear(epoch=epoch)
                    return finish("pending", f"未找到唯一的「{goal}」（命中{len(matches)}处），未继续点击。")
                if guide:
                    return self._annotate(on_guide, matches[0].bbox, matches[0].text, "double_click")
                # Keep the verified window identity and replace only the OCR candidates.
                candidate_view = replace(view, boxes=tuple(matches))
                await planner.act({"action": "double_click_id", "id": 1},
                                  candidate_view, switch, stopped, task=task)
                actions.append(f"双击 {goal}")
                return finish("done", f"已双击「{goal}」。")
            previous = None
            while len(actions) < self.max_steps:
                if stopped():
                    raise InterruptedError
                current = Turn(task[:512], " → ".join(actions), goal, title, started)
                turns = (*history[-2:], current)
                raw = await planner.bounded(lambda: planner.request(self.config, turns, view, **request_options),
                                            stopped, planner.REQUEST_TIMEOUT)
                action = planner.parse_action(raw, len(view.boxes))
                if stopped():
                    raise InterruptedError
                kind = action["action"]
                goal = action.get("active_goal") or goal
                if kind == "done" or action.get("active_goal") == "done":
                    return finish("done", action.get("reason") or "目标已完成。")
                if guide:
                    if kind not in {"click_id", "double_click_id"}:
                        return self._guide_only()
                    box = view.boxes[action["id"] - 1]
                    return self._annotate(on_guide, box.bbox, box.text, kind.removesuffix("_id"))
                if not live:
                    return finish("preview", f"[演练] {kind} {action.get('reason', '')}", action=kind)
                signature = (kind, action[planner.FIELDS[kind]], view)
                if signature == previous:
                    return finish("pending", "界面未变化，已暂停重复操作，请补充位置或目标。")
                previous = signature
                await planner.act(action, view, switch, stopped, task=task)
                actions.append(f"{kind} {action[planner.FIELDS[kind]]}")
                remember()
                after = await observe()
                if after.hwnd != view.hwnd and (kind not in {"open_path", "double_click_id"}
                                                or after.window_class not in planner.EXPLORER):
                    raise planner.UnsafeWindow
                view, title = after, after.title
                if goal and title.split(" - ")[0].strip().casefold() == goal.casefold():
                    return finish("done", f"已到达「{goal}」。")
            return finish("max_steps", f"已达到 {self.max_steps} 步上限，已暂停，可补充目标位置。")
        except InterruptedError as exc:
            if switch.stopped:
                self.memory.clear(epoch=epoch)
            reason = "emergency_stop" if switch.stopped else str(exc) or "cancelled"
            return finish("cancelled", f"当前任务已中止 [{reason}]", cancelled=True, reason=reason)
        except (TimeoutError, httpx.TimeoutException):
            return finish("timeout", "观察或纯文本请求超时，已停止。")
        except planner.InvalidAction as exc:
            if on_log:
                on_log(f"{'local-resume' if local else 'planner'} rejected [{exc.code}] steps={len(actions)}")
            return finish("invalid", f"{exc}，已停止。请说出具体目标。", reason=exc.code)
        except PermissionError:
            return finish("blocked", "窗口权限阻止了操作 [uipi_blocked]", uipi_blocked=True)
        except planner.UnsafeWindow as exc:
            reason = str(exc) or "window_changed"
            return finish("blocked", f"前台窗口不可用或已变化，已停止 [{reason}]", reason=reason)
        except (httpx.HTTPError, ProviderError):
            return finish("offline", "纯文本服务连接失败，请检查网络和配置。")
        except Exception:
            return finish("unavailable", "窗口观察或纯文本服务不可用，已停止。")
        finally:
            if monitor is not None:
                monitor.stop()

    async def run_screen_task(
        self,
        task: str,
        *,
        live: bool = False,
        provider_spec: str | None = None,
        decider_spec: str | None = None,
        max_turns: int = 4,
        on_log=None,
        killswitch=None,
        exclude_rect: tuple[float, float, float, float] | None = None,
        ocr_wait_s: float = 0.0,
        voice_cancelled: Callable[[], bool] | None = None,
        guide: bool = False,
        on_guide: Callable[[GuideAnnotation], None] | None = None,
    ) -> AgentResult:
        """Run local commands before text planning or explicitly selected vision.

        Positive ocr_wait_s replaces the default fast budget with a polling deadline.
        """
        guide = bool(guide or self.config.mode == "guide")
        live = live and not guide
        epoch = self.memory.begin()
        pending = self.memory.pending_open
        try:
            result = await self._route_screen(
                task, epoch=epoch, live=live, provider_spec=provider_spec, decider_spec=decider_spec,
                max_turns=max_turns, on_log=on_log, killswitch=killswitch, exclude_rect=exclude_rect,
                ocr_wait_s=ocr_wait_s, voice_cancelled=voice_cancelled, guide=guide, on_guide=on_guide)
            if result.ok and live and not result.meta.get("guide") and result.channel.startswith("instant-"):
                intent = instant.match(task)
                if pending and self.memory.current(epoch) and self.memory.pending_open == pending and intent:
                    detail = result.meta.get("detail", "")
                    if detail.startswith("Opened folder "):
                        directory = detail.removeprefix("Opened folder ")
                    elif result.meta.get("click_reason") in {"explorer_list", "desktop_icon"} and result.meta.get("clicks") == 2:
                        directory = intent.text
                    else:
                        directory = None
                    if directory and Path(directory).name.casefold() != pending.casefold():
                        from ..safety import KillSwitch
                        return await self._run_text(task, epoch, live, killswitch or KillSwitch(),
                                                    voice_cancelled, exclude_rect, directory=directory, on_log=on_log)
                if not intent or intent.kind != "type":
                    self.memory.record(task[:256], intent.kind if intent else result.channel,
                                       hwnd_title=result.meta.get("target_window", ""), epoch=epoch)
            return result
        finally:
            if killswitch is not None and killswitch.stopped:
                self.memory.clear(epoch=epoch)

    async def _route_screen(self, task, *, epoch, live, provider_spec, decider_spec, max_turns,
                            on_log, killswitch, exclude_rect, ocr_wait_s, voice_cancelled,
                            guide: bool = False, on_guide: Callable[[GuideAnnotation], None] | None = None):
        from ..act.backend import make_input_backend
        from ..act.executor import Executor
        from ..act.interrupt import UserInputMonitor
        from ..brain import Brain, BrainConfig
        from ..capture.backends import make_backend
        from ..capture.capturer import Capturer
        from ..capture.displays import cursor_position, pick_display
        from ..capture.gate import ChangeGate
        from ..capture.ring import FrameRing
        from ..clock import SessionClock
        from ..commands import parse_line
        from ..decide import get_decider
        from ..providers import get_provider
        from ..providers._http import aclose_all
        from ..safety import KillSwitch, SafetyGate
        from ..tasks import TaskStore
        from ..telemetry import Telemetry

        started = time.perf_counter()
        logs: list[str] = []

        def emit(msg: str) -> None:
            logs.append(msg)
            if on_log:
                on_log(msg)

        from ..voice_win import is_stop_voice_command

        if instant.is_session_cancel(task) or is_stop_voice_command(task):
            self.cancel_session()
            if killswitch is not None:
                killswitch.trigger("紧急停止")
            return AgentResult(target="screen", ok=False, channel="instant-local", model="instant",
                               error="已中止", meta={"cancelled": True, "interrupted": True})
        if (killswitch and killswitch.stopped) or (voice_cancelled and voice_cancelled()):
            reason = "emergency_stop" if killswitch and killswitch.stopped else "voice_cancelled"
            emit(f"已中止 [{reason}]")
            return AgentResult(target="screen", ok=False, channel="instant-local", model="instant",
                               error=f"已中止 [{reason}]", meta={"cancelled": True, "reason": reason})

        effective_guide = bool(guide or self.config.mode == "guide")
        intent = instant.match(task, is_final=True)
        step_guide = effective_guide or bool(intent and intent.kind == "guide_target")
        if intent and intent.kind == "guide_mode":
            return AgentResult("screen", True, channel="guide-mode", model="instant",
                               output="已开启引导模式，只指路" if intent.text == "on" else "已关闭引导模式",
                               meta={"instant": True, "guide_mode": intent.text, "acted": False})

        # ---- Fast Path 0: Multi-step Chinese chain ("打开明日方舟，等5秒，点击开始游戏，然后点开始唤醒") ----
        chain_steps = instant.split_chinese_chain(task)
        if chain_steps is not None:
            step_guide = step_guide or any(
                (part_intent := instant.match(part)) and part_intent.kind in {"guide_mode", "guide_target"}
                for part in chain_steps)
            if any(instant.is_session_cancel(part) or is_stop_voice_command(part)
                   or ((step := instant.match(part)) and step.kind == "stop")
                   for part in chain_steps):
                self.cancel_session()
                if killswitch is not None:
                    killswitch.trigger("紧急停止")
                return AgentResult(target="screen", ok=False, channel="instant-chain", model="chain",
                                   error="已中止", meta={"cancelled": True})
            emit(f"⛓️ 多步连发命中 ({len(chain_steps)} 步)：{' → '.join(chain_steps)}")
            step_outputs: list[str] = []
            ks_chain = killswitch or KillSwitch()
            for idx, step_text in enumerate(chain_steps, 1):
                if ks_chain.stopped:
                    return AgentResult(
                        target="screen",
                        ok=False,
                        channel="instant-chain",
                        model="chain",
                        output="\n".join(step_outputs),
                        error="已由用户急停中止连发队列",
                        duration_sec=round(time.perf_counter() - started, 2),
                        meta={"chain": True, "completed_steps": idx - 1, "total_steps": len(chain_steps)},
                    )
                emit(f"▶ 步骤 {idx}/{len(chain_steps)}：{step_text}")
                step_res = await self.run_screen_task(
                    step_text,
                    live=live and not step_guide, guide=step_guide, on_guide=on_guide,
                    provider_spec=provider_spec,
                    decider_spec=decider_spec,
                    max_turns=max_turns,
                    on_log=on_log,
                    killswitch=ks_chain,
                    exclude_rect=exclude_rect,
                    voice_cancelled=voice_cancelled,
                    ocr_wait_s=12.0 if idx > 1 else 0.0,
                )
                step_outputs.append(f"[{idx}/{len(chain_steps)}] {step_text}: {step_res.output or step_res.error}")
                if not step_res.ok:
                    return AgentResult(
                        target="screen",
                        ok=False,
                        channel=step_res.channel or "instant-chain",
                        model=step_res.model or "chain",
                        output="\n".join(step_outputs),
                        error=step_res.error,
                        duration_sec=round(time.perf_counter() - started, 2),
                        meta={**step_res.meta, "chain": True, "failed_step": idx, "total_steps": len(chain_steps)},
                    )
                # Brief settle gap after UI actions so the next screen starts rendering cleanly
                if idx < len(chain_steps) and not step_res.meta.get("waited"):
                    if await _async_interruptible_sleep(_delay("MULTI_STEP_GAP", MULTI_STEP_GAP_MS), ks_chain):
                        return AgentResult(
                            target="screen",
                            ok=False,
                            channel="instant-chain",
                            model="chain",
                            output="\n".join(step_outputs),
                            error="已由用户急停中止连发队列",
                            duration_sec=round(time.perf_counter() - started, 2),
                            meta={"chain": True, "completed_steps": idx, "total_steps": len(chain_steps)},
                        )
            return AgentResult(
                target="screen",
                ok=True,
                channel="instant-chain",
                model=f"chain ({len(chain_steps)} steps)",
                output="\n".join(step_outputs),
                duration_sec=round(time.perf_counter() - started, 2),
                meta={"chain": True, "steps": len(chain_steps),
                      **({"guide": True, "acted": False} if step_guide else {})},
            )

        # ---- Fast Path 1: 1ms local instant command (open app/shortcut/scroll/keys/click_text/wait) ----
        # Polite variants of 点一下 retain the generic parser's final-only semantics.
        if sys.platform == "win32" and instant._clean(task) == "点一下":
            intent = instant.Intent("popup_edge")

        class ScreenExecutor(Executor):
            async def execute(self, cmd, frame):
                res = await super().execute(cmd, frame)
                is_click = (intent is not None and intent.kind == "click") or cmd.verb == "click"
                if live and is_click and getattr(self.backend, "invalidates_on_release", False) is not True:
                    from ..capture.ocr_win import invalidate_cache

                    invalidate_cache(reason="post_click")
                return res

        search_start = None

        def local_result(ok, message, **meta):
            if step_guide:
                meta.update(guide=True, acted=False)
            if meta.get("ocr") and search_start is not None:
                meta["ocr_ms"] = (time.perf_counter() - search_start) * 1000
            reason = "uipi_blocked" if meta.get("uipi_blocked") else meta.get("reason")
            emit(f"{message} [{reason}]" if reason else message)
            return AgentResult(
                target="screen", ok=ok, channel="instant-local", model="instant",
                output=message if ok else "", error=None if ok else message, meta=meta,
                duration_sec=round(time.perf_counter() - started, 3),
            )

        guard = None

        def aborted(channel="instant-local", model="instant"):
            reason = (guard.reason if guard else "") or "interrupted"
            message = ("急停中止点击" if reason == "emergency_stop" else "点击中止") + f" [{reason}]"
            emit(message)
            return AgentResult(
                target="screen", ok=False, channel=channel, model=model,
                error=message, meta={"cancelled": True, "reason": reason,
                                                    "uipi_blocked": reason == "uipi_blocked"},
                duration_sec=round(time.perf_counter() - started, 3),
            )

        if intent and intent.kind == "stop":
            self.cancel_session()
            if killswitch is not None:
                killswitch.trigger("紧急停止")
            return aborted()
        if step_guide:
            live = False
            if intent and intent.kind in {"guide_target", "open", "bare_label"}:
                intent = replace(intent, kind="click_text", smart_double=intent.smart_double or intent.kind == "open")
            if intent and intent.kind not in {"click_text", "popup_close", "popup_edge", "click_anywhere"}:
                return self._guide_only()
        if instant.reject_pointer_phrase(task):
            return local_result(False, "未执行，请确认指令", ocr=False)

        if intent and intent.kind in {"popup_edge", "popup_close", "safe_back", "click_anywhere"}:
            monitor = None
            try:
                guard = _ClickGuard(killswitch or KillSwitch(), voice_cancelled)
                if live:
                    monitor, error = self.kernel.start_live_monitor(guard.switch, on_kill=self.cancel_session)
                    if error:
                        return local_result(False, "Esc×2 急停监听不可用，已阻止操作", blocked=True)
                if intent.kind == "click_anywhere":
                    return await _run_click_anywhere(
                        guard, live, exclude_rect, local_result, aborted,
                        partial(self._annotate, on_guide) if step_guide else None,
                    )
                return await _run_popup(intent.kind, guard, live, exclude_rect, local_result, aborted,
                                        partial(self._annotate, on_guide) if step_guide else None)
            except InterruptedError:
                return aborted()
            except Exception as exc:
                return local_result(False, f"弹窗操作失败：{exc}", status="error")
            finally:
                if monitor is not None:
                    monitor.stop()

        if intent and intent.kind == "blind_click":
            if not live:
                return local_result(True, f"[演练] {task}")
            if sys.platform != "win32":
                return local_result(False, "盲点点击仅支持 Windows")
            from .._win32 import get_blind_click_point

            guard = _ClickGuard(killswitch or KillSwitch(), voice_cancelled)
            executor = Executor(make_input_backend(live=True), SessionClock(), guard.switch, live=True)
            try:
                if guard.stopped:
                    return aborted()
                x, y = get_blind_click_point()
                if guard.stopped:
                    return aborted()
                check = self.kernel.check_point(x, y, allow_desktop=True)
                if guard.stopped:
                    return aborted()
                if check.uipi_blocked:
                    return local_result(False, "UIPI 拦截了点击", uipi_blocked=True)
                if check.reason == "self_process":
                    return local_result(False, "已阻止点击 Freefall 自身窗口", self_window=True)
                if not check.allowed:
                    return local_result(False, "已阻止点击受保护窗口", blocked=True, reason=check.reason)
                guard.allow_hwnd(check.info.get("hwnd"))
                if not await _post_click(executor, guard, x, y, intent.button, intent.count):
                    return aborted()
                return local_result(True, f"已执行{task} @ ({x}, {y})", x=x, y=y, clicks=intent.count)
            finally:
                executor.release_all()

        if intent and intent.kind == "window_action":
            if not live:
                return local_result(True, f"[演练] {task}")
            from .._win32 import execute_window_action, send_window_hotkey
            from ..capture.ocr_win import invalidate_cache

            try:
                res = execute_window_action(intent.text, send_hotkey=send_window_hotkey)
            finally:
                invalidate_cache(reason="window_action")
            return local_result(res.ok, res.message, blocked=res.blocked, uipi_blocked=res.uipi_blocked)

        smart = intent is not None and (intent.smart_double or intent.kind == "open")

        async def slow(drive=None):
            return await self._run_text(task, epoch, live, killswitch or KillSwitch(), voice_cancelled,
                                        exclude_rect, drive, on_log=emit, guide=step_guide, on_guide=on_guide)

        drive = intent.text if intent and intent.kind == "open_drive" else (
            instant.extract_drive_letter(intent.text) if smart else None)
        if drive and not step_guide:
            if self.memory.active_goal:
                return await slow(drive)
            return local_result(*_open_drive(drive, live))

        if intent is not None and intent.kind == "wait":
            wait_s = max(0.2, intent.dx / 1000.0)
            emit(f"⏱️ 等待 {wait_s:.1f} 秒...")
            if live:
                ks_w = killswitch or KillSwitch()
                if await _async_interruptible_sleep(wait_s, ks_w):
                    return AgentResult(
                        target="screen",
                        ok=False,
                        channel="instant-local",
                        model="instant (wait)",
                        error="已由用户急停中止等待",
                        duration_sec=round(time.perf_counter() - started, 2),
                    )
            return AgentResult(
                target="screen",
                ok=True,
                channel="instant-local",
                model="instant (wait)",
                output=f"{'已等待' if live else '[演练] 将等待'} {wait_s:.1f} 秒",
                duration_sec=round(time.perf_counter() - started, 2),
                meta={"instant": True, "waited": True, "seconds": wait_s},
            )

        if instant.is_pending_verb_prefix(task) and not (intent and intent.kind in {"press", "click"}):
            if instant._clean(task).rstrip().endswith("的"):
                return local_result(False, "指令不完整，请说出完整名称，例如“打开我的世界”。", incomplete=True, ocr=False)
            emit(f"⏸ 指令不完整「{task.strip()}」，可说：关弹窗/点叉号/随便点（跳过 OCR）")
            return AgentResult(
                target="screen",
                ok=False,
                channel="instant-local",
                model="instant (0ms)",
                error="指令不完整，可说：关弹窗/点叉号/随便点",
                duration_sec=round(time.perf_counter() - started, 3),
                meta={"incomplete": True, "ocr": False},
            )

        effective_vision = provider_spec if provider_spec is not None else (self.config.vision_provider or "")
        effective_vision = effective_vision.strip()
        if effective_vision.lower() in ("none", "off"):
            effective_vision = ""
        text_only = sys.platform == "win32" and not effective_vision
        if text_only and instant.is_continuation(task):
            if self.classify_target(task) != "screen":
                return local_result(False, "没有可继续的屏幕目标，请明确要执行的屏幕操作。", incomplete=True)
            return await slow()
        find_label = instant.explorer_find_label(task) if text_only and (live or (step_guide and not intent)) else ""
        find_guard = find_underlying = None
        if find_label and find_label.casefold() not in _COMMON_WIN_FOLDERS:
            from .._win32 import inspect_ocr_target
            from .text_planner import EXPLORER

            find_guard = _ClickGuard(killswitch or KillSwitch(), voice_cancelled)
            info = find_guard.initial
            if getattr(info, "blocked_reason", None) == "self_process":
                find_underlying = inspect_ocr_target()
                if find_underlying:
                    info, _ = find_underlying
            if getattr(info, "root_class_name", "") in EXPLORER:
                return await self._run_text(task, epoch, live, find_guard.switch, voice_cancelled,
                                            exclude_rect, on_log=emit, find_target=(find_label, info, find_underlying),
                                            guide=step_guide, on_guide=on_guide)
        elif text_only and not step_guide and instant.needs_text_plan(task) and (not intent or intent.kind in {"click_text", "open"}):
            return await slow()

        # Literal finds outside Explorer share the opening scan, without activating a hit.
        bare_label: str | None = find_label or None
        if step_guide and not intent and not bare_label and instant.needs_text_plan(task):
            return await slow()
        if not bare_label and intent is None and (sys.platform == "win32" or step_guide):
            from ..capture.ocr_win import SINGLE_CHAR_WHITELIST
            cleaned = instant._clean(task).strip("《》「」『』\"'")
            if len(cleaned) == 1 and cleaned not in SINGLE_CHAR_WHITELIST:
                return local_result(False, "请说出更完整的目标", ocr=False)
            if (
                (2 <= len(cleaned) <= 10 or cleaned in SINGLE_CHAR_WHITELIST)
                and "\n" not in cleaned
                and not re.search(r"[？?]|(什么|怎么|为什么|多少|哪里|帮我查|帮我看|给我看|屏幕|画面|页面|网页|描述|总结|翻译|写代码|重构)", cleaned)
            ):
                bare_label = cleaned

        if intent is not None or bare_label is not None:
            if intent is not None and intent.kind == "open":
                emit(f"⚡ 毫秒快车道命中: open {intent.text!r} ({'实战' if live else '演练'})")
                if not live:
                    return AgentResult(
                        target="screen",
                        ok=True,
                        channel="instant-local",
                        model="instant (0ms)",
                        output=f"[演练] 瞬时匹配：打开「{intent.text}」（切到实战模式即可 0.05s 直接打开）",
                        duration_sec=round(time.perf_counter() - started, 3),
                        meta={"instant": True, "live": False},
                    )
                ok, detail = open_windows_target(intent.text)
                if ok:
                    from ..capture.ocr_win import clear_ocr_cache

                    clear_ocr_cache()
                    return AgentResult(
                        target="screen",
                        ok=True,
                        channel="instant-local",
                        model="instant (0ms)",
                        output=f"已立即打开：{detail}",
                        duration_sec=round(time.perf_counter() - started, 3),
                        meta={"instant": True, "live": True, "detail": detail},
                    )
                emit(f"本地快捷方式未直接命中「{intent.text}」({detail})，尝试本地中文 OCR...")
                bare_label = intent.text

            if (intent is not None and intent.kind == "click_text") or bare_label is not None:
                target_label = intent.text if (intent is not None and intent.kind == "click_text") else bare_label
                click_button = intent.button if (intent is not None and intent.kind == "click_text") else "left"
                click_count = intent.count if (intent is not None and intent.kind == "click_text") else 1
                assert target_label is not None
                labels = []
                if smart and not step_guide:
                    match = resolve_app_target(target_label)
                    if match:
                        if intent.smart_double and match.path and os.path.isfile(match.path):
                            if not live:
                                return local_result(True, f"[演练] 将打开 {match.canonical_name}")
                            return local_result(*_open_shortcut(match))
                        labels.extend(match.ocr_candidates)
                labels.append(target_label)
                if intent and intent.kind == "open" and instant._clean(task).endswith("文件夹"):
                    labels.append(target_label + "文件夹")
                labels = list(dict.fromkeys(labels))
                if sys.platform == "win32" or step_guide:
                    from .._win32 import get_active_target_window_rect, inspect_ocr_target
                    from ..capture.ocr_win import (
                        SINGLE_CHAR_WHITELIST, compute_frame_hash, image_rect, search_text,
                        stretch_image_contrast, take_prefetched_match,
                    )
                    from .text_planner import EXPLORER

                    if len(target_label) == 1 and target_label not in SINGLE_CHAR_WHITELIST:
                        return local_result(False, "请说出更完整的目标", ocr=False)
                    cancelled = threading.Event()

                    guard = find_guard or _ClickGuard(killswitch or KillSwitch(), voice_cancelled)
                    executor = None if step_guide else Executor(
                        make_input_backend(live=live), SessionClock(), guard.switch, live=live)

                    opening = live and text_only and (bool(find_label) or (intent is not None and intent.kind == "open"))
                    info = guard.initial

                    def is_self_process(window):
                        return (getattr(window, "blocked_reason", None) == "self_process"
                                or getattr(window, "pid", None) == os.getpid())

                    behind_hud = is_self_process(info)
                    underlying = find_underlying if find_guard else (inspect_ocr_target() if behind_hud else None)
                    if underlying:
                        u_info, _ = underlying
                        if is_self_process(u_info):
                            underlying = None
                            info = None
                        else:
                            info = u_info
                    elif behind_hud:
                        info = None
                    window_class = getattr(info, "root_class_name", "") if info is not None else ""
                    explorer = (opening and info is not None and window_class in EXPLORER
                                and getattr(info, "safe", False) and not info.uipi_blocked)
                    desktop = (opening and info is not None and window_class in {"Progman", "WorkerW"}
                               and not info.uipi_blocked)
                    target_hwnd = ((getattr(info, "root_hwnd", None) or getattr(info, "hwnd", 0))
                                   if underlying else (0 if behind_hud else guard.initial_hwnd))
                    expected_pid = getattr(info, "pid", None)

                    can_remember = (opening and info is not None and target_hwnd
                                    and (desktop or getattr(info, "safe", False)) and not info.uipi_blocked)
                    mode = "guide" if step_guide else "explorer" if explorer else "opening" if opening else None

                    def missed_open(*, timed_out=False):
                        if not can_remember or guard.stopped or not self.memory.current(epoch):
                            return None
                        if underlying and inspect_ocr_target() != underlying:
                            guard.reason = "window_changed"
                            return ocr_aborted()
                        self.memory.record(task[:256], "open_miss", target_label, getattr(info, "title", ""), epoch=epoch)
                        return local_result(False, f"未找到「{target_label}」，切换目录后将继续查找。",
                                            ocr=True, status="miss", active_goal=target_label, timed_out=timed_out)

                    def timeout_result():
                        emit(f"OCR 预算耗尽 class={window_class} hwnd={target_hwnd} attempt={attempt}")
                        return missed_open(timed_out=True) or local_result(
                            False, "识别超时，请重试", ocr=True, status="timeout")

                    ocr_aborted = partial(aborted, "instant-ocr", "windows-ocr (zh-CN)")
                    # asyncio.run waits for its default pool even after cancellation.
                    timing = None
                    # A timed-out snapshot can still occupy its thread when fresh OCR starts.
                    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="screen-ocr")
                    cap_backend = wgc_frame = None
                    tier0_outcome_gate: uia_tier0.SnapshotOutcomeGate | None = None

                    class _CaptureIntegrityVeto(Exception):
                        def __init__(self, status):
                            super().__init__(status)
                            self.status = status

                    def gate_veto():
                        return tier0_outcome_gate.veto_status if tier0_outcome_gate is not None else None

                    def check_gate():
                        if veto := gate_veto():
                            raise _CaptureIntegrityVeto(veto)

                    def ocr_veto():
                        if veto := gate_veto():
                            return veto
                        live_target = guard.inspect()
                        if is_self_process(live_target):
                            fresh_underlying = inspect_ocr_target()
                            live_target = fresh_underlying[0] if fresh_underlying else None
                            if is_self_process(live_target):
                                live_target = None
                        live_veto = _ocr_integrity_veto(
                            info, live_target, expected_hwnd=target_hwnd, expected_pid=expected_pid,
                        )
                        # Foreground and integrity probes can outlast the pending MTA call.
                        return gate_veto() or live_veto

                    def capture_ocr_image():
                        nonlocal wgc_frame
                        if wgc_frame is not None:
                            wgc_frame.close()
                            wgc_frame = None
                        if getattr(cap_backend, "supports_wgc_frame", False) is True:
                            if veto := ocr_veto():
                                raise _CaptureIntegrityVeto(veto)
                            wgc_frame = cap_backend.grab_frame(display, native_edge)
                            if veto := ocr_veto():
                                if wgc_frame is not None:
                                    wgc_frame.close()
                                    wgc_frame = None
                                raise _CaptureIntegrityVeto(veto)
                            if wgc_frame is not None:
                                return wgc_frame.attach_to_image(wgc_frame.image)
                        if veto := ocr_veto():
                            raise _CaptureIntegrityVeto(veto)
                        img = cap_backend.grab(display, native_edge)
                        if veto := ocr_veto():
                            raise _CaptureIntegrityVeto(veto)
                        return img

                    try:
                        if guard.stopped:
                            return ocr_aborted()

                        # The environment off switch also applies to an already constructed Config.
                        uia_enabled = self.config.uia_tier0_enabled and os.getenv("FREEFALL_UIA_TIER0") != "0"
                        tier0_hit = None
                        bypass_ocr_cache = False

                        def tier0_blocked(status):
                            if status == "unknown_integrity":
                                return local_result(False, "无法确认目标窗口的安全级别，已停止读取和点击。",
                                                    status=status, reason=status, blocked=True,
                                                    tier="uia_tier0", ocr=False)
                            if status == "blocked_integrity":
                                return local_result(False, "Windows 安全隔离（UIPI）阻止了读取目标窗口，未点击。",
                                                    status=status, reason="uipi_blocked", uipi_blocked=True,
                                                    blocked=True, tier="uia_tier0", ocr=False)
                            message = {
                                "disabled": f"目标「{target_label}」当前处于禁用状态，未点击。",
                                "ambiguous": "找到多个同名目标，请指定位置",
                                "identity_mismatch": "目标控件已变化，已中止点击。",
                                "timeout": "验证目标超时，已中止点击。",
                            }.get(status, "无法确认目标控件，已中止点击。")
                            return local_result(False, message, status=status, reason=status,
                                                blocked=True, tier="uia_tier0", ocr=False)

                        foreground_click = (
                            uia_enabled and live and not step_guide and not find_label and not behind_hud
                            and intent is not None and intent.kind == "click_text"
                            and target_hwnd and not instant.extract_drive_letter(target_label)
                        )
                        foreground = self.kernel.check_foreground(inspect_fg=lambda: info) if foreground_click else None
                        if foreground and foreground.uipi_blocked:
                            return tier0_blocked("blocked_integrity")
                        if foreground and foreground.allowed and getattr(info, "safe", False):
                            tier0_start = time.perf_counter()
                            try:
                                lookup = await self._tier0.locate(
                                    target_label, target_hwnd, exclude_rect, pool, guard,
                                )
                            except PermissionError:
                                lookup = _Tier0Lookup("blocked_integrity", 0)
                            except Exception as exc:
                                emit(f"UIA Tier 0 异常 [{type(exc).__name__}]")
                                lookup = _Tier0Lookup("error", 0)
                            status, tier0_hit = lookup.status, lookup.candidate
                            tier0_outcome_gate = lookup.outcome_gate
                            bypass_ocr_cache = lookup.bypass_cache
                            tier0_ms = (time.perf_counter() - tier0_start) * 1000
                            emit(f"UIA Tier 0 [{status}] {tier0_ms:.1f}ms")
                            if status == "password":
                                return local_result(False, "不能使用密码占位符定位控件，未点击。",
                                                    status=status, blocked=True, ocr=False)
                            if guard.stopped:
                                return aborted("instant-uia", "windows-uia")
                            if status == "cancelled" or not self.memory.current(epoch):
                                guard.reason = "session_cancelled"
                                return aborted("instant-uia", "windows-uia")
                            if tier0_hit is None and (not lookup.allow_ocr or not is_ocr_fallback_allowed(status)):
                                return tier0_blocked(status)

                        hit = tier0_hit
                        uia_hit = None
                        if hit is None:
                            display = pick_display(0)
                            search_start = time.perf_counter()
                            if uia_enabled and sys.platform == "win32" and not explorer and (
                                window_class in {"Progman", "WorkerW"}
                                or (behind_hud and underlying is None)
                                or step_guide
                            ):
                                from ..capture.desktop_uia import find_desktop_icon

                                uia_hit = find_desktop_icon(labels, exclude_rect=exclude_rect, display=display)
                                if uia_hit is not None:
                                    hit = uia_hit
                                    emit(f"⚡ 桌面 UIA 命中「{uia_hit.name}」@ {uia_hit.center} {uia_hit.elapsed_ms:.1f}ms")
                        if hit is None:
                            cap_backend = make_backend("auto")
                            # Capture at FULL native display resolution so Chinese game/UI fonts stay razor-sharp for OCR
                            native_edge = max(int(display.width_pt), int(display.height_pt), 1920)
                            timing = {"WinRT": 0.0, "RapidOCR": 0.0}
                            cached = None
                            if not bypass_ocr_cache:
                                if veto := ocr_veto():
                                    raise _CaptureIntegrityVeto(veto)
                                cached = take_prefetched_match(target_hwnd, display, labels[0], exclude_rect)
                                if cached is not None and (veto := ocr_veto()):
                                    raise _CaptureIntegrityVeto(veto)
                            if cached and _needs_pinyin_check(labels[0], cached[0]):
                                cached = None  # Recheck against all candidates on a fresh frame.
                            emit(f"OCR 预热{'命中' if cached else '未命中'} {(time.perf_counter()-search_start)*1000:.1f}ms")
                            if cached:
                                hit, (width, height) = cached
                            else:
                                hit = None
                                img = capture_ocr_image()
                                width, height = img.width, img.height
                                sx_scale = width / max(1.0, display.width_pt)
                                img_exclude = image_rect(exclude_rect, display, (width, height))
                                if underlying:
                                    rect = underlying[1]
                                elif behind_hud or window_class in {"Progman", "WorkerW"}:
                                    rect = None
                                else:
                                    rect = get_active_target_window_rect()
                                if exclude_rect and rect == exclude_rect:
                                    rect = None
                                img_focus = image_rect(rect, display, (width, height))
                                emit(f"OCR class={window_class} hwnd={target_hwnd} HUD={behind_hud} "
                                     f"frame={width}x{height} ROI={img_focus} 准备={(time.perf_counter()-search_start)*1000:.1f}ms")
                            if guard.stopped:
                                return ocr_aborted()
                            emit(f"🔍 本地极速找字：「{target_label}」...")
                            ocr_deadline = time.monotonic() + ocr_wait_s if ocr_wait_s > 0 else None
                            budget_end = search_start + OCR_FAST_BUDGET_S
                            attempt = 0
                            stretched = ocr_failed = False
                            while hit is None:
                                fuzzy = None
                                target_readable = False
                                for label in labels:
                                    if guard.stopped:
                                        return ocr_aborted()
                                    remaining = 4.0 if ocr_deadline else budget_end - time.perf_counter()
                                    if remaining <= 0:
                                        return timeout_result()
                                    pass_start = time.perf_counter()
                                    recognize = partial(
                                        search_text, img, label, exclude_rect=img_exclude,
                                        hwnd=target_hwnd, dpi_scale=getattr(display, "scale", sx_scale),
                                        cancelled=(
                                            (lambda: cancelled.is_set() or bool(gate_veto()))
                                            if tier0_outcome_gate is not None else cancelled.is_set
                                        ),
                                        timing=timing, timeout_s=remaining,
                                        focus_rect=img_focus, bypass_cache=bypass_ocr_cache or attempt > 0,
                                        **({"mode": mode} if mode else {}),
                                    )

                                    def run_recognize(recognize=recognize):
                                        check_gate()
                                        return recognize()

                                    try:
                                        result = await _screen_lookup(pool, guard, run_recognize)
                                        check_gate()
                                        if result is None:
                                            return ocr_aborted()
                                    except _CaptureIntegrityVeto:
                                        raise
                                    except TimeoutError:
                                        check_gate()
                                        return timeout_result()
                                    except Exception as ocr_exc:
                                        check_gate()
                                        is_codex_vision = split_spec(effective_vision)[0] in ("chatgpt", "codex")
                                        fb_label = "回退 Codex 视觉" if is_codex_vision else f"回退视觉大脑 ({effective_vision})"
                                        emit("本地 OCR 暂不可用" if text_only else f"本地 OCR 暂不可用({ocr_exc})，{fb_label}")
                                        ocr_failed = True
                                        break
                                    pass_s = time.perf_counter() - pass_start
                                    emit(f"OCR 第{attempt + 1}轮 {result.status} 耗时={pass_s*1000:.1f}ms "
                                         f"预算={remaining*1000:.1f}ms")
                                    if result.status == "timeout":
                                        return timeout_result()
                                    if result.status == "ambiguous":
                                        return local_result(False, "找到多个同名目标，请指定位置", ocr=True, status=result.status)
                                    hit = result.match
                                    if label == target_label:
                                        target_readable = getattr(result, "readable", False)
                                    if _needs_pinyin_check(label, hit):
                                        if label == target_label:
                                            fuzzy = hit
                                        hit = None
                                    if hit is not None:
                                        break
                                if (hit is None and not ocr_failed and not guard.stopped
                                        and re.search(r"[\u3400-\u9fff].*[\u3400-\u9fff]", target_label)):
                                    check = partial(
                                        _rerank_ocr_frame, img, target_label, hwnd=target_hwnd,
                                        dpi=getattr(display, "scale", sx_scale), mode=mode,
                                        focus=img_focus, exclude=img_exclude, tier=getattr(fuzzy, "tier", None),
                                        readable=target_readable,
                                    )

                                    def run_rerank(check=check):
                                        check_gate()
                                        return check()

                                    hit = await asyncio.get_running_loop().run_in_executor(pool, run_rerank)
                                    check_gate()
                                if guard.stopped:
                                    return ocr_aborted()
                                if fuzzy and hit is None:
                                    return local_result(False, "未找到唯一安全的同音目标，未点击。",
                                                        ocr=True, status="ambiguous")
                                if hit is not None or ocr_failed or stretched:
                                    break
                                if guard.stopped:
                                    return ocr_aborted()
                                if opening and not ocr_deadline and getattr(result, "readable", False):
                                    break
                                # A completed Explorer miss is useful evidence. Don't kill the
                                # resident worker on a speculative pass unlikely to fit.
                                if explorer and not ocr_deadline and budget_end - time.perf_counter() < pass_s + 0.15:
                                    break
                                delay = OCR_RESCAN_INTERVAL_MS / 1000
                                if ocr_deadline is not None:
                                    delay = min(delay, ocr_deadline - time.monotonic())
                                elif attempt >= OCR_RESCAN_MAX_RETRIES:
                                    delay = 0
                                else:
                                    delay = min(0.1, budget_end - time.perf_counter())
                                attempt += 1
                                if delay <= 0:
                                    img = stretch_image_contrast(img)
                                    stretched = True
                                else:
                                    if await _async_interruptible_sleep(delay, guard):
                                        return ocr_aborted()
                                    fresh = capture_ocr_image()
                                    if (not ocr_deadline and fresh.size == img.size
                                            and compute_frame_hash(fresh) == compute_frame_hash(img)):
                                        # No new evidence. Only try the contrast pass, once.
                                        fresh = stretch_image_contrast(fresh)
                                        stretched = True
                                    img = fresh
                                    width, height = img.width, img.height
                        if guard.stopped:
                            return ocr_aborted()
                        check_gate()
                        if hit is not None:
                            if tier0_hit is not None:
                                # UIA supplies physical screen coordinates, including negative monitor origins.
                                sx, sy = tier0_hit.rect.center
                                matched_name = tier0_hit.name
                                hit_channel, hit_model = "instant-uia", "windows-uia"
                                meta = {
                                    "uia": True, "ocr": False, "x": sx, "y": sy, "matched": matched_name,
                                    "uia_ms": tier0_ms, "click_ms": 0.0, "tier": "uia_tier0", "cache_hit": False,
                                }
                            elif uia_hit is not None:
                                sx, sy = float(uia_hit.center[0]), float(uia_hit.center[1])
                                matched_name = uia_hit.name
                                dx1, dy1 = round(display.x), round(display.y)
                                dx2, dy2 = round(display.x + display.width_pt), round(display.y + display.height_pt)
                                ux1, uy1, ux2, uy2 = uia_hit.bbox
                                hit_bbox = (
                                    max(dx1, min(dx2 - 1, ux1)),
                                    max(dy1, min(dy2 - 1, uy1)),
                                    max(dx1 + 1, min(dx2, ux2)),
                                    max(dy1 + 1, min(dy2, uy2)),
                                )
                                hit_channel, hit_model = "instant-uia", "windows-uia"
                                meta = {
                                    "uia": True, "ocr": False, "x": int(sx), "y": int(sy), "matched": matched_name,
                                    "uia_ms": uia_hit.elapsed_ms, "click_ms": 0.0,
                                    "tier": "desktop_uia", "cache_hit": False,
                                }
                            else:
                                sx = display.x + hit.x * (display.width_pt / max(1, width))
                                sy = display.y + hit.y * (display.height_pt / max(1, height))
                                matched_name = hit.matched_text
                                hit_bbox = None
                                hit_channel, hit_model = "instant-ocr", "windows-ocr (zh-CN)"
                                meta = {
                                    "ocr": True, "x": int(sx), "y": int(sy), "matched": matched_name,
                                    "ocr_ms": (time.perf_counter() - search_start) * 1000, "click_ms": 0.0,
                                    "tier": getattr(hit, "tier", ""), "cache_hit": getattr(hit, "cache_hit", False),
                                }
                            if step_guide:
                                if hit_bbox is None:
                                    dx = display.width_pt / max(1, width)
                                    dy = display.height_pt / max(1, height)
                                    l, t, r, b = hit.bbox
                                    hit_bbox = (round(display.x + l*dx), round(display.y + t*dy),
                                                round(display.x + r*dx), round(display.y + b*dy))
                                action = ("right_click" if click_button == "right" else
                                          "double_click" if click_count == 2 or smart else "click")
                                return self._annotate(on_guide, hit_bbox, matched_name, action, meta)
                            if not live:
                                tag = "桌面 UIA" if uia_hit is not None else "OCR"
                                return AgentResult(
                                    target="screen",
                                    ok=True,
                                    channel=hit_channel,
                                    model=hit_model,
                                    output=f"[演练] {tag} 已命中「{matched_name}」(匹配度 {hit.score}) @ ({int(sx)}, {int(sy)})",
                                    duration_sec=round(time.perf_counter() - started, 3),
                                    meta=meta,
                                )
                            if find_label:
                                return local_result(True, f"已找到「{target_label}」。", status="done", **meta)
                            from .._win32 import focus_window_at

                            expected_hwnd = target_hwnd if explorer or tier0_hit is not None else 0
                            point = self.kernel.check_point(sx, sy, expected_hwnd=expected_hwnd,
                                                            allow_desktop=tier0_hit is None)
                            win_info = point.info
                            if guard.stopped:
                                return aborted(hit_channel, hit_model)
                            if point.uipi_blocked or win_info.get("uipi_blocked"):
                                emit("点击中止 [uipi_blocked]")
                                win_title = win_info.get("title") or "目标窗口"
                                return AgentResult(
                                    target="screen",
                                    ok=False,
                                    channel=hit_channel + "-uipi",
                                    model=hit_model,
                                    error=(
                                        f"已找到「{matched_name}」@ ({int(sx)}, {int(sy)})，但「{win_title}」正在以管理员权限运行，"
                                        "Windows 安全隔离（UIPI）拦截了点击。请点右上角【🛡️ 管理员重启】或双击「Freefall-Windows-管理员.bat」启动。"
                                    ),
                                    duration_sec=round(time.perf_counter() - started, 3),
                                    meta={**meta, "uipi_blocked": True, "reason": "uipi_blocked", "target_window": win_title},
                                )

                            if not point.allowed:
                                guard.reason = "console_window" if point.reason == "console_window" else "occluded"
                                return aborted(hit_channel, hit_model)

                            # Activate target window (game/launcher) first so the first click isn't eaten by focus activation
                            from .._win32 import decide_click_count_at

                            decision = decide_click_count_at(
                                round(sx), round(sy), requested_count=click_count, smart_double=smart,
                            )
                            click_count = decision.click_count
                            meta["click_reason"] = decision.reason
                            click_started = time.perf_counter()
                            if guard.stopped:
                                return aborted(hit_channel, hit_model)
                            guard.allow_hwnd(win_info.get("hwnd"))
                            # Win32 focus_window_at is synchronous and cannot be preempted mid-call.
                            # Recheck the deadline on return and again before every physical mouse_down.
                            check_gate()
                            focused = focus_window_at(sx, sy)
                            check_gate()
                            validate: _Tier0Press | _OutcomeGatePress | None = None
                            if tier0_hit is not None:
                                if focused is not True and (not focused or focused != target_hwnd):
                                    _invalidate_tier0("identity_mismatch")
                                    return tier0_blocked("identity_mismatch")
                                validate = _Tier0Press(
                                    self._tier0, lookup, self.kernel, guard, lambda: self.memory.current(epoch),
                                    pool, target_hwnd, round(sx), round(sy),
                                )
                                if not validate.check_window():
                                    if validate.status:
                                        return tier0_blocked(validate.status)
                                    return aborted(hit_channel, hit_model)
                            elif tier0_outcome_gate is not None:
                                validate = _OutcomeGatePress(tier0_outcome_gate, guard)
                            if not await _post_click(executor, guard, sx, sy, click_button, click_count,
                                                     validate_point=validate):
                                if validate and validate.status:
                                    return tier0_blocked(validate.status)
                                return aborted(hit_channel, hit_model)
                            meta["click_ms"] = (time.perf_counter() - click_started) * 1000
                            return AgentResult(
                                target="screen",
                                ok=True,
                                channel=hit_channel,
                                model=hit_model,
                                output=f"已极速{'双击' if click_count == 2 else '点击'}「{matched_name}」@ ({int(sx)}, {int(sy)})",
                                duration_sec=round(time.perf_counter() - started, 3),
                                meta={**meta, "clicks": click_count},
                            )
                        if step_guide:
                            return local_result(False, "本地 OCR 暂不可用" if ocr_failed else
                                                f"未找到「{target_label}」，请确认目标在屏幕上。", ocr=True, status="miss")
                        if not ocr_failed and (pending_result := missed_open()):
                            return pending_result
                        if text_only and intent and intent.kind == "click_text":
                            return local_result(False, "本地 OCR 暂不可用" if ocr_failed else "未找到明确点击目标，未点击。",
                                                ocr=True, status="miss")
                        if not ocr_failed and not text_only:
                            emit(f"本地 OCR 未在当前画面找到「{target_label}」，回退视觉大脑 ({effective_vision})")
                    except _CaptureIntegrityVeto as exc:
                        if exc.status == "window_changed":
                            guard.reason = "window_changed"
                            guard.cancelled = True
                            return ocr_aborted()
                        return tier0_blocked(exc.status)
                    finally:
                        cancelled.set()
                        pool.shutdown(wait=False, cancel_futures=True)
                        if wgc_frame is not None:
                            wgc_frame.close()
                        if getattr(cap_backend, "supports_wgc_frame", False) is True:
                            cap_backend.close()
                        if executor is not None:
                            executor.release_all()
                        if timing:
                            # A timed-out native call can still finish on its detached worker.
                            timing = timing.copy()
                            active = timing.get("active")
                            if active:
                                timing[active[0]] += (time.perf_counter() - active[1]) * 1000
                            emit(f"OCR WinRT={timing['WinRT']:.1f}ms 兜底 RapidOCR={timing['RapidOCR']:.1f}ms")

            if intent is not None and intent.kind not in ("open", "click_text"):
                display = pick_display(0)
                cx, cy = cursor_position()
                px = (int(cx - display.x), int(cy - display.y))
                try:
                    lines = instant.plan(intent, int(display.width_pt), int(display.height_pt), px)
                except Exception:
                    lines = instant.plan(intent, int(display.width_pt), int(display.height_pt), None)
                emit(f"⚡ 毫秒快车道命中: {' ; '.join(lines)} ({'实战' if live else '演练'})")
                clock = SessionClock()
                ks = killswitch or KillSwitch()
                backend = make_input_backend(live=live)
                if getattr(backend, "invalidates_on_release", False) is True:
                    backend.killswitch = ks
                executor = ScreenExecutor(backend, clock, ks, live=live)
                from ..types import Frame

                fake_frame = Frame(b"", int(display.width_pt), int(display.height_pt), 0.0, display=display)
                try:
                    for line in lines:
                        cmd = parse_line(line)
                        if cmd is not None:
                            res = await executor.execute(cmd, fake_frame)
                            if res.error:
                                return AgentResult(
                                    target="screen",
                                    ok=False,
                                    channel="instant-local",
                                    model="instant (0ms)",
                                    error=res.error,
                                    duration_sec=round(time.perf_counter() - started, 3),
                                )
                    if live and intent.kind != "click":
                        from ..capture.ocr_win import clear_ocr_cache

                        clear_ocr_cache()
                    return AgentResult(
                        target="screen",
                        ok=True,
                        channel="instant-local",
                        model="instant (0ms)",
                        output=("已立即执行: " if live else "[演练] 瞬时指令: ") + " ; ".join(lines),
                        duration_sec=round(time.perf_counter() - started, 3),
                        meta={"instant": True, "live": live, "lines": lines},
                    )
                finally:
                    executor.release_all()

        if step_guide or not effective_vision:
            return await slow()

        try:
            vendor = split_spec(effective_vision)[0]
            preset = presets.resolve_preset(vendor)
            if preset is not None:
                _, vision_model = presets.resolve_spec(effective_vision, vision=True)
                if not preset.supports_images:
                    raise ValueError(f"{preset.id} 不支持视觉输入")
                resolved_vision = f"{preset.id}:{vision_model}"
            else:
                resolved_vision = effective_vision
            if is_dataclass(self.config):
                cfg = replace(self.config, provider=resolved_vision,
                              decider=decider_spec or "local", max_turns=max_turns)
            else:
                cfg = load_config(overrides={
                    "provider": resolved_vision,
                    "decider": decider_spec or "local",
                    "max_turns": max_turns,
                })
            provider = get_provider(cfg.provider, cfg)
            if getattr(provider, "supports_images", True) is False:
                raise ValueError(f"{resolved_vision} 不支持视觉输入")
        except Exception as exc:
            return AgentResult(target="screen", ok=False, channel="freefall-screen",
                               model=effective_vision, error=redact(str(exc)))
        emit(f"回退视觉大脑 ({effective_vision})")
        clock = SessionClock()
        ks = killswitch or KillSwitch()
        tele = Telemetry(cfg.runs_dir, clock)
        tasks_store = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)
        cap_backend = None
        capturer = None
        monitor = None
        executor = None
        try:
            decider = get_decider(cfg.decider, cfg)
            display = pick_display(cfg.display)
            cap_backend = make_backend("auto")
            ring = FrameRing(cfg.ring_size)
            capturer = Capturer(
                cap_backend,
                display,
                clock,
                ring,
                fps=cfg.fps,
                max_edge=cfg.max_edge,
                jpeg_quality=cfg.jpeg_quality,
                gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
            )
            input_backend = make_input_backend(live=live)
            if getattr(input_backend, "invalidates_on_release", False) is True:
                input_backend.killswitch = ks
            executor = ScreenExecutor(input_backend, clock, ks, live=live)
            safety = SafetyGate(
                decider,
                threshold=cfg.risk_threshold,
                timeout_s=cfg.risk_timeout_s,
                mode=cfg.risk_check,
                confirm=None,
                live=live,
                confirmations=False,
            )

            emit(
                f"Freefall 视觉引擎启动 | 模式={'实战 Drive (双按 Esc 急停)' if live else '演练 Dry-run'} "
                f"| 视觉={provider.name} | 屏幕={int(display.width_pt)}x{int(display.height_pt)}"
            )
            capturer.start()

            bcfg = BrainConfig(
                max_turns=cfg.max_turns,
                max_seconds=cfg.max_seconds,
                max_tokens=cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                dry_run=not live,
                show_events=False,
            )
            brain = Brain(
                provider=provider,
                decider=decider,
                ring=ring,
                executor=executor,
                gate=safety,
                clock=clock,
                telemetry=tele,
                tasks=tasks_store,
                killswitch=ks,
                printer=emit,
                cursor=cursor_position,
                ax_chain=None,
                config=bcfg,
            )

            if live and sys.platform == "win32":
                loop = asyncio.get_running_loop()

                def on_kill():
                    self.cancel_session()
                    loop.call_soon_threadsafe(emit, "[急停] 检测到连按两次 Esc，立即停止")

                monitor = UserInputMonitor(
                    ks,
                    on_user_input=lambda kind: loop.call_soon_threadsafe(brain.interrupt, f"user {kind}"),
                    on_kill=on_kill,
                ).start()
                brain.user_idle = monitor.idle_for
                if monitor.error:
                    return AgentResult(
                        target="screen",
                        ok=False,
                        channel="freefall-screen",
                        model=provider.name,
                        error=f"无法启动 Windows Esc×2 急停监听（{monitor.error}），已安全中止实战模式。",
                        duration_sec=round(time.perf_counter() - started, 2),
                    )

            run_result = await brain.run(task)
            summary = getattr(run_result, "summary", "") or ""
            status = getattr(run_result, "status", "done")
            run_err = getattr(run_result, "error", None)
            ok = (not ks.stopped) and status in {"done", "asked", "max_turns", "unverified"}
            return AgentResult(
                target="screen",
                ok=ok,
                channel="freefall-screen",
                model=provider.name,
                output=(summary or "\n".join(logs[-12:])),
                error="已由用户急停中止" if ks.stopped else run_err,
                duration_sec=round(time.perf_counter() - started, 2),
                meta={"decider": decider.name, "live": live, "status": status, "summary": summary},
            )
        except Exception as exc:
            return AgentResult(
                target="screen",
                ok=False,
                channel="freefall-screen",
                model=effective_vision,
                output="\n".join(logs[-10:]),
                error=redact(str(exc)),
                duration_sec=round(time.perf_counter() - started, 2),
            )
        finally:
            try:
                if capturer is not None:
                    capturer.stop()
            finally:
                if getattr(cap_backend, "supports_wgc_frame", False) is True:
                    cap_backend.close()
            if monitor is not None:
                monitor.stop()
            if executor is not None:
                executor.release_all()
            tasks_store.close()
            tele.close()
            if split_spec(resolved_vision)[0] in ("chatgpt", "codex"):
                await chatgpt.close_all()
            await aclose_all()

    # ---- Unified dispatch ----
    def classify_target(self, task: str) -> str:
        chat = self.config.chat_provider
        default = "llm" if chat and presets.canonical_vendor(split_spec(chat)[0]) != "deepseek" else "deepseek"
        return classify_target(task, has_active_goal=bool(self.memory.active_goal), default_chat=default)

    def dispatch(
        self,
        target: str,
        prompt: str,
        *,
        cwd: str | None = None,
        sandbox: str = "read-only",
        provider_spec: str | None = None,
        vision_provider: str | None = None,
        deepseek_model: str = "deepseek-chat",
        voice_input: bool = False,
        live: bool = False,
        auto_send_agy_ui: bool = False,
        on_log=None,
        killswitch=None,
        exclude_rect: tuple[float, float, float, float] | None = None,
        ocr_wait_s: float = 0.0,
        voice_cancelled: Callable[[], bool] | None = None,
        guide: bool = False,
        on_guide: Callable[[GuideAnnotation], None] | None = None,
    ) -> AgentResult:
        chosen = self.classify_target(prompt) if target == "auto" else target.lower()
        intent = instant.match(prompt)
        if guide or self.config.mode == "guide" or (intent and intent.kind in {"guide_mode", "guide_target"}):
            chosen = "screen"
        if chosen == "llm":
            return self.run_llm(prompt, provider_spec=provider_spec, voice_input=voice_input)
        if chosen == "codex":
            return self.run_codex(prompt, cwd=cwd, sandbox=sandbox)
        if chosen == "deepseek":
            return self.run_deepseek(prompt, model=deepseek_model, voice_input=voice_input)
        if chosen == "antigravity":
            return self.run_antigravity(prompt, auto_send_ui=auto_send_agy_ui)
        if chosen == "screen":
            runner = self
            if provider_spec:
                # Keep session memory and cancellation shared without changing concurrent requests.
                from copy import copy

                runner = copy(self)
                runner.config = replace(self.config, planner_provider=provider_spec)
                runner.kernel = WindowsActionKernel(runner.config)
            return asyncio.run(
                runner.run_screen_task(
                    prompt, provider_spec=vision_provider,
                    live=live, guide=guide, on_guide=on_guide,
                    on_log=on_log,
                    killswitch=killswitch,
                    exclude_rect=exclude_rect,
                    ocr_wait_s=ocr_wait_s,
                    voice_cancelled=voice_cancelled,
                )
            )
        return AgentResult(target=chosen, ok=False, error=f"未知目标: {chosen}")
