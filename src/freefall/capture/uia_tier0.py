"""Bounded, read-only Windows UIA snapshots. Only Python values leave the MTA."""
from __future__ import annotations

import ctypes
import math
import os
import queue
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

MAX_DEPTH = 30
MAX_CANDIDATES = 400
MAX_VISITED = 3000
MAX_BUDGET_MS = 400
_COINIT_MULTITHREADED = 0
_PASSWORD = "[PASSWORD]"
_RemainingMs = Callable[[], int]

Tier0Status = Literal[
    "ok", "empty_tree", "blocked_integrity", "timeout", "circuit_open", "unavailable", "error"
]
RevalidateStatus = Literal[
    "ok", "drifted", "missing", "renamed", "disabled", "blocked_integrity",
    "timeout", "circuit_open", "unavailable", "error",
]


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.right) // 2, (self.top + self.bottom) // 2

    def is_valid(self) -> bool:
        return self.width > 0 and self.height > 0


@dataclass(frozen=True)
class ControlCandidate:
    runtime_id: tuple[int, ...]
    automation_id: str
    name: str
    control_type: str
    rect: Rect
    is_enabled: bool
    is_offscreen: bool
    is_password: bool = False

    def __post_init__(self) -> None:
        if self.is_password:
            object.__setattr__(self, "name", _PASSWORD)


@dataclass(frozen=True)
class SnapshotResult:
    status: Tier0Status
    hwnd: int
    candidates: tuple[ControlCandidate, ...]
    visited_nodes: int
    truncated: bool
    elapsed_ms: float
    error: str | None = None
    request_id: int = 0


@dataclass(frozen=True)
class RevalidateResult:
    status: RevalidateStatus
    candidate: ControlCandidate | None = None
    match_kind: str | None = None
    drift_px: float = 0.0
    elapsed_ms: float = 0.0
    error: str | None = None
    request_id: int = 0


class _UiaComBackend(Protocol):
    """Worker-only operations. Elements and iterators are apartment-local."""

    def co_initialize_ex(self, flags: int) -> None: ...
    def co_uninitialize(self) -> None: ...
    def window_info(self, hwnd: int) -> tuple[int, int]: ...
    def is_blocked(self, pid: int) -> bool: ...
    def root(self, hwnd: int, remaining_ms: _RemainingMs) -> Any: ...
    def children(self, parent: Any, remaining_ms: _RemainingMs) -> Iterator[Any]: ...
    def identity(self, element: Any) -> tuple[int, int]: ...
    def candidate(self, element: Any) -> ControlCandidate: ...


def _prepare_dpi() -> None:
    try:
        from freefall._win32 import ensure_dpi_aware

        ensure_dpi_aware()
    except (ImportError, AttributeError, OSError, RuntimeError):
        # A host may already have selected its process DPI mode.
        pass


def _uipi_blocked(pid: int) -> bool:
    try:
        from freefall._win32 import _check_pid_uipi_blocked

        return _check_pid_uipi_blocked(pid)
    except (ImportError, AttributeError):
        # UIA access-denied HRESULTs are still checked at the worker boundary.
        return False


_import_lock = threading.Lock()


class _RealUiaComBackend:
    """Create, use and release the UIA client on the provider's worker."""

    def co_initialize_ex(self, flags: int) -> None:
        if sys.platform != "win32":
            raise ImportError("Windows UI Automation requires Windows")
        # comtypes calls CoInitializeEx(sys.coinit_flags) on its first import.
        # Use that initialization once, and explicitly initialize later workers.
        with _import_lock:
            if "comtypes" in sys.modules:
                import comtypes

                comtypes.CoInitializeEx(flags)
            else:
                absent = object()
                previous = getattr(sys, "coinit_flags", absent)
                sys.coinit_flags = flags
                try:
                    import comtypes
                finally:
                    if previous is absent:
                        del sys.coinit_flags
                    else:
                        sys.coinit_flags = previous
        self._com = comtypes
        self._client = self._condition = self._cache = None

    def co_uninitialize(self) -> None:
        self._condition = self._cache = self._client = None
        self._com.CoUninitialize()

    def _connect(self) -> None:
        from comtypes.client import CreateObject, GetModule

        uia = GetModule("UIAutomationCore.dll")
        # The legacy coclass lacks IUIAutomation2 on modern Windows.
        cls = getattr(uia, "CUIAutomation8", uia.CUIAutomation)
        client = CreateObject(cls, interface=uia.IUIAutomation).QueryInterface(uia.IUIAutomation2)
        cache = client.CreateCacheRequest()
        cache.TreeScope = uia.TreeScope_Element
        for prop in (
            uia.UIA_RuntimeIdPropertyId, uia.UIA_AutomationIdPropertyId, uia.UIA_NamePropertyId,
            uia.UIA_ControlTypePropertyId, uia.UIA_BoundingRectanglePropertyId,
            uia.UIA_IsEnabledPropertyId, uia.UIA_IsOffscreenPropertyId, uia.UIA_IsPasswordPropertyId,
            uia.UIA_ProcessIdPropertyId, uia.UIA_NativeWindowHandlePropertyId,
        ):
            cache.AddProperty(prop)
        self._type_names = {
            value: key.removeprefix("UIA_").removesuffix("ControlTypeId")
            for key, value in vars(uia).items()
            if key.startswith("UIA_") and key.endswith("ControlTypeId")
        }
        self._runtime_id = uia.UIA_RuntimeIdPropertyId
        self._children_scope = uia.TreeScope_Children
        self._condition = client.CreateTrueCondition()
        self._cache = cache
        self._client = client

    def window_info(self, hwnd: int) -> tuple[int, int]:
        _prepare_dpi()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if not hwnd:
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            hwnd = user32.GetForegroundWindow() or 0
        pid = ctypes.c_ulong()
        if hwnd:
            thread_id = user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
            if not thread_id and ctypes.get_last_error() == 5:
                raise PermissionError("Window access denied")
        return hwnd, pid.value

    def is_blocked(self, pid: int) -> bool:
        return _uipi_blocked(pid)

    def _timeouts(self, remaining_ms: int) -> None:
        # Leave time to inspect the tree even if UIA falls back to a proxy.
        self._client.ConnectionTimeout = min(100, max(1, remaining_ms // 2))
        self._client.TransactionTimeout = remaining_ms

    def root(self, hwnd: int, remaining_ms: _RemainingMs) -> Any:
        if self._client is None:
            self._connect()
        self._timeouts(remaining_ms())
        return self._client.ElementFromHandle(hwnd)

    def children(self, parent: Any, remaining_ms: _RemainingMs) -> Iterator[Any]:
        self._timeouts(remaining_ms())
        found = parent.FindAllBuildCache(self._children_scope, self._condition, self._cache)
        remaining_ms()
        if found:
            for index in range(found.Length):
                yield found.GetElement(index)

    def identity(self, element: Any) -> tuple[int, int]:
        return int(element.CachedNativeWindowHandle or 0), int(element.CachedProcessId)

    def candidate(self, element: Any) -> ControlCandidate:
        password = bool(element.CachedIsPassword)
        rect = element.CachedBoundingRectangle
        kind = int(element.CachedControlType)
        runtime = element.GetCachedPropertyValue(self._runtime_id)
        return ControlCandidate(
            tuple(int(part) for part in runtime or ()),
            str(element.CachedAutomationId or ""),
            _PASSWORD if password else str(element.CachedName or ""),
            self._type_names.get(kind, str(kind)),
            Rect(rect.left, rect.top, rect.right, rect.bottom),
            bool(element.CachedIsEnabled), bool(element.CachedIsOffscreen), password,
        )


@dataclass(frozen=True)
class _Limits:
    depth: int
    candidates: int
    visited: int

    def capped(self, depth: int | None, candidates: int | None, visited: int | None) -> _Limits:
        def cap(value: int | None, ceiling: int) -> int:
            return ceiling if value is None else max(0, min(value, ceiling))

        return _Limits(cap(depth, self.depth), cap(candidates, self.candidates), cap(visited, self.visited))


@dataclass(frozen=True)
class _Request:
    request_id: int
    hwnd: int
    limits: _Limits
    clock: Callable[[], float]
    started: float
    budget_ms: int
    wall_deadline: float
    future: Future[SnapshotResult] = field(default_factory=Future)

    def remaining(self) -> float:
        # Enforce wall time even when a test clock stands still.
        return min(
            self.wall_deadline - time.perf_counter(),
            self.started + self.budget_ms / 1000 - self.clock(),
        )

    def check(self) -> int:
        remaining = self.remaining()
        if remaining <= 0:
            raise TimeoutError
        return min(self.budget_ms, math.ceil(remaining * 1000))

    def result(
        self, status: Tier0Status, *, candidates: tuple[ControlCandidate, ...] = (),
        visited: int = 0, truncated: bool = False, error: str | None = None,
    ) -> SnapshotResult:
        return SnapshotResult(
            status, self.hwnd, candidates, visited, truncated or status == "timeout",
            self.budget_ms - self.remaining() * 1000, error, self.request_id,
        )


def _failure(exc: Exception) -> Tier0Status:
    code = getattr(exc, "hresult", None) or getattr(exc, "winerror", 0) or 0
    code = code & 0xFFFFFFFF if isinstance(code, int) else 0
    if isinstance(exc, PermissionError) or code in (5, 0x80070005):
        return "blocked_integrity"
    if isinstance(exc, TimeoutError) or code in (1460, 0x800705B4, 0x8001011F, 0x80131505):
        return "timeout"
    if isinstance(exc, ImportError):
        return "unavailable"
    return "error"


def _collect(
    backend: _UiaComBackend, req: _Request, excluded: frozenset[int],
) -> SnapshotResult:
    """The HWND is the anchor. Its immediate children are at depth one."""
    limits = req.limits
    candidates: list[ControlCandidate] = []
    visited = 0
    own_pid = os.getpid()
    checked: set[int] = set()

    def allowed(hwnd: int, pid: int) -> bool:
        req.check()
        if pid == own_pid or hwnd in excluded:
            return False
        if pid and pid not in checked:
            if backend.is_blocked(pid):
                raise PermissionError("UIA blocked by window integrity")
            checked.add(pid)
        return True

    try:
        req.check()
        if not (limits.depth and limits.candidates and limits.visited):
            return req.result("empty_tree", truncated=True)
        if req.hwnd in excluded:
            return req.result("empty_tree")
        hwnd, pid = backend.window_info(req.hwnd)
        req.check()
        if not hwnd or not pid or not allowed(hwnd, pid):
            return req.result("empty_tree")
        req.check()
        root = backend.root(hwnd, req.check)
        req.check()
        if root is None:
            return req.result("empty_tree")

        # One lazy iterator per level. Breaking never pulls an extra sibling.
        stack = [backend.children(root, req.check)]
        while stack:
            req.check()
            element = next(stack[-1], None)
            req.check()
            if element is None:
                stack.pop()
                continue
            visited += 1
            include = allowed(*backend.identity(element))
            if include:
                req.check()
                cand = backend.candidate(element)
                if cand.rect.is_valid() and not cand.is_offscreen:
                    candidates.append(cand)
            req.check()
            if (len(stack) >= limits.depth or visited >= limits.visited
                    or len(candidates) >= limits.candidates):
                break
            if include:
                stack.append(backend.children(element, req.check))
        return req.result(
            "ok" if candidates else "empty_tree", visited=visited,
            candidates=tuple(candidates), truncated=bool(stack),
        )
    except Exception as exc:
        # Never put exception objects (and the COM references in their frames) on the Future.
        return req.result(_failure(exc), visited=visited, error=type(exc).__name__)


def _worker(
    jobs: queue.SimpleQueue[_Request | None], backend: _UiaComBackend | None, excluded: frozenset[int],
) -> None:
    if backend is None:
        backend = _RealUiaComBackend()
    startup_error = None
    try:
        backend.co_initialize_ex(_COINIT_MULTITHREADED)
    except Exception as exc:
        startup_error = type(exc).__name__
    try:
        while (req := jobs.get()) is not None:
            if not req.future.set_running_or_notify_cancel():
                continue
            if startup_error:
                result = req.result("unavailable", error=startup_error)
            else:
                result = _collect(backend, req, excluded)
            req.future.set_result(result)
    finally:
        if startup_error is None:
            backend.co_uninitialize()


def _normalize(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _match(cand: ControlCandidate, live: tuple[ControlCandidate, ...]) -> RevalidateResult:
    limit = max(0.5 * max(cand.rect.width, cand.rect.height), 40.0)

    def drift(item: ControlCandidate) -> float:
        return math.dist(cand.rect.center, item.rect.center)

    kind = "runtime_id"
    matches = [item for item in live if cand.runtime_id and item.runtime_id == cand.runtime_id]
    if not matches:
        kind = "automation_id"
        matches = [item for item in live if cand.automation_id and item.automation_id == cand.automation_id]
    name = _normalize(cand.name)
    if not matches and name and not cand.is_password:
        kind = "name+nearby"
        matches = [
            item for item in live
            if not item.is_password and _normalize(item.name) == name and drift(item) <= limit
        ]
    if not matches:
        return RevalidateResult("missing")
    item = min(matches, key=drift)
    distance = drift(item)
    status: RevalidateStatus = "ok"
    if distance > limit:
        status = "drifted"
    elif not (cand.is_password or item.is_password) and _normalize(item.name) != name:
        status = "renamed"
    elif not item.is_enabled:
        status = "disabled"
    return RevalidateResult(status, item, kind, distance)


class Tier0Provider:
    """Serialize UIA work on one daemon. Both APIs share a timeout breaker."""

    def __init__(
        self, *, backend: _UiaComBackend | None = None, self_hwnds: Iterable[int] = (),
        max_depth: int = 30, max_candidates: int = 400, max_visited: int = 3000,
        default_budget_ms: int = 400, failure_threshold: int = 3, cooldown_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = _Limits(MAX_DEPTH, MAX_CANDIDATES, MAX_VISITED).capped(
            max_depth, max_candidates, max_visited,
        )
        self._budget_ms = min(MAX_BUDGET_MS, max(0, default_budget_ms))
        self._threshold = max(1, failure_threshold)
        self._cooldown = max(0.0, cooldown_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._closed = False
        self._last_id = self._timeouts = self._ignore_through = 0
        self._open_until: float | None = None
        self._jobs: queue.SimpleQueue[_Request | None] = queue.SimpleQueue()
        self._thread = threading.Thread(
            target=_worker, args=(self._jobs, backend, frozenset(self_hwnds) - {0}),
            name="Freefall-UIA-MTA", daemon=True,
        )
        self._thread.start()

    def __enter__(self) -> Tier0Provider:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self, timeout_s: float = 1.0) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._jobs.put(None)
        self._thread.join(max(0.0, timeout_s))

    def _record(self, result: SnapshotResult, probe: bool) -> None:
        with self._lock:
            # Calls already in flight when the breaker opened cannot close it.
            if result.request_id <= self._ignore_through:
                return
            self._timeouts = self._timeouts + 1 if result.status == "timeout" else 0
            if self._timeouts >= self._threshold or (probe and result.status not in ("ok", "empty_tree")):
                self._open_until = self._clock() + self._cooldown
                self._ignore_through = self._last_id
            elif probe:
                self._open_until = None

    def snapshot(
        self, hwnd: int, budget_ms: int = 400, *, max_depth: int | None = None,
        max_candidates: int | None = None, max_visited: int | None = None,
    ) -> SnapshotResult:
        budget_ms = max(0, min(budget_ms, self._budget_ms))
        wall_deadline = time.perf_counter() + budget_ms / 1000
        started = self._clock()
        limits = self._limits.capped(max_depth, max_candidates, max_visited)
        with self._lock:
            self._last_id += 1
            req = _Request(self._last_id, hwnd, limits, self._clock, started, budget_ms, wall_deadline)
            if self._closed:
                return req.result("unavailable", error="Provider closed")
            probe = self._open_until is not None
            if self._open_until is not None:
                if started < self._open_until:
                    return req.result("circuit_open")
                self._open_until = math.inf  # Reserve the only half-open probe.
            self._jobs.put(req)
        try:
            result = req.future.result(timeout=max(0.0, req.remaining()))
        except TimeoutError:
            req.future.cancel()  # Skip queued work. A running call owns only its own Future.
            result = req.result("timeout")
        self._record(result, probe)
        return result

    def revalidate(
        self, cand: ControlCandidate, hwnd: int = 0, budget_ms: int = 150,
    ) -> RevalidateResult:
        """Check the target again, using the foreground HWND when hwnd is zero."""
        started = self._clock()
        snap = self.snapshot(hwnd, budget_ms)
        if snap.status in ("ok", "empty_tree"):
            result = _match(cand, snap.candidates)
        else:
            result = RevalidateResult(snap.status, error=snap.error)
        elapsed_ms = max(snap.elapsed_ms, (self._clock() - started) * 1000)
        return replace(result, elapsed_ms=elapsed_ms, request_id=snap.request_id)
