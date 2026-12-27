"""Bounded, read-only Windows UIA snapshots. Only Python values leave the MTA."""
from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import CancelledError, Future
from ctypes.wintypes import POINT
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, cast

from . import _uia_com_static as static

MAX_DEPTH = 30
MAX_CANDIDATES = 400
MAX_VISITED = 3000
MAX_BUDGET_MS = 400
_COINIT_MULTITHREADED = 0
_PASSWORD = "[PASSWORD]"
_RemainingMs = Callable[[], int]
_Integrity = Literal["allowed", "blocked_integrity", "unknown"]
_WindowKey = tuple[int, int, str]
_ROWS = {"ListItem", "DataItem", "TreeItem"}
_ITEM_NAME = "System.ItemNameDisplay"
_STRUCTURAL = {"Pane", "Window", "ScrollBar", "Thumb", "Separator", "TitleBar",
               "ToolBar", "StatusBar", "Group"}

SAFETY_VETO_STATUSES: frozenset[str] = frozenset({
    "blocked_integrity", "unknown_integrity", "disabled", "ambiguous", "identity_mismatch", "renamed",
})
OCR_FALLBACK_STATUSES: frozenset[str] = frozenset({
    "empty_tree", "timeout", "busy", "circuit_open", "com_error", "error", "unsupported",
    "unavailable", "incomplete", "miss", "unsafe_label",
})


def is_ocr_fallback_allowed(status: str) -> bool:
    return status in OCR_FALLBACK_STATUSES


Tier0Status = Literal[
    "ok", "empty_tree", "blocked_integrity", "timeout", "circuit_open", "unavailable", "error",
    "busy", "unsupported", "cancelled", "unknown_integrity",
    "disabled", "ambiguous", "identity_mismatch", "renamed",
]
RevalidateStatus = Literal[
    "ok", "drifted", "missing", "renamed", "disabled", "blocked_integrity",
    "timeout", "circuit_open", "unavailable", "error", "cancelled",
    "incomplete", "busy", "unsupported", "ambiguous", "identity_mismatch", "unknown_integrity",
]


class SnapshotOutcomeGate:
    """Share one snapshot's veto across the MTA, executor and OCR capture checks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._veto: Tier0Status | None = None
        self._fallback_claimed = False

    @property
    def veto_status(self) -> Tier0Status | None:
        with self._lock:
            return self._veto

    def publish_veto(self, status: str) -> None:
        if status not in SAFETY_VETO_STATUSES:
            return
        with self._lock:
            # A claim is provisional. Even later vetoes must reach the capture checks.
            if self._veto is None or (self._veto == "unknown_integrity" and status == "blocked_integrity"):
                self._veto = cast(Tier0Status, status)

    def claim_timeout_fallback(self) -> Tier0Status | None:
        with self._lock:
            if self._veto is None:
                self._fallback_claimed = True
            return self._veto


class _UiaUnsupportedError(RuntimeError):
    """The local UIA installation or its static bindings are unusable."""


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        if any(type(v) is not int for v in (self.left, self.top, self.right, self.bottom)):
            raise TypeError("UIA bounds must be integers")
        if not self.is_valid():
            raise ValueError("UIA bounds must have positive area")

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

    def contains(self, other: Rect) -> bool:
        return (self.left <= other.left and other.right <= self.right
                and self.top <= other.top and other.bottom <= self.bottom)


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
    hwnd: int = 0
    parent_runtime_id: tuple[int, ...] = ()
    parent_key: str = ""
    primary_label_runtime_id: tuple[int, ...] = ()
    primary_label_automation_id: str = ""
    is_keyboard_focusable: bool = False
    is_invokable: bool = False

    @property
    def label_runtime_id(self) -> tuple[int, ...]:
        return self.primary_label_runtime_id

    def __post_init__(self) -> None:
        if self.is_password:
            object.__setattr__(self, "name", _PASSWORD)


@dataclass(frozen=True)
class DropStats:
    dropped_empty_name: int = 0
    dropped_control_type: int = 0
    dropped_offscreen: int = 0
    dropped_zero_rect: int = 0
    dropped_pid_unknown: int = 0
    budget_hit: bool = False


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
    drop_stats: DropStats = field(default_factory=DropStats)
    negative_cache_hit: bool = False
    skipped_branch: bool = False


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
    def window_info(self, hwnd: int) -> tuple[int, int] | _WindowKey: ...
    def integrity_status(self, pid: int) -> _Integrity: ...
    def root(self, hwnd: int, remaining_ms: _RemainingMs) -> Any: ...
    def children(self, parent: Any, remaining_ms: _RemainingMs) -> Iterator[Any]: ...
    def element_from_point(self, x: int, y: int, remaining_ms: _RemainingMs) -> Any: ...
    def parent(self, element: Any, remaining_ms: _RemainingMs) -> Any: ...
    def identity(self, element: Any) -> tuple[int, int]: ...
    def container(self, element: Any) -> tuple[tuple[int, ...], str]: ...
    def candidate(self, element: Any) -> ControlCandidate | None: ...
    def item_display_value(self, element: Any, remaining_ms: _RemainingMs, *, expected_pid: int) -> str: ...


def _prepare_dpi() -> None:
    try:
        from freefall._win32 import ensure_dpi_aware

        ensure_dpi_aware()
    except (ImportError, AttributeError, OSError, RuntimeError):
        # A host may already have selected its process DPI mode.
        pass


def _integrity_status(pid: int) -> _Integrity:
    if pid <= 0:
        return "unknown"
    try:
        from freefall._win32 import _check_pid_uipi_blocked

        blocked = _check_pid_uipi_blocked(pid)
    except Exception as exc:
        return "blocked_integrity" if _failure(exc) == "blocked_integrity" else "unknown"
    if blocked is False:
        return "allowed"
    return "blocked_integrity" if blocked is True else "unknown"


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
        self._client = self._walker = self._cache = None

    def co_uninitialize(self) -> None:
        self._not_supported = self._walker = self._cache = self._client = None
        self._com.CoUninitialize()

    def _connect(self) -> None:
        try:
            bindings = static.load_uia_static_bindings()
            client = self._com.CoCreateInstance(
                bindings.CLSID_CUIAutomation8, interface=bindings.IUIAutomation2,
            )
            self._initialize_client(client)
        except Exception as exc:
            raise _UiaUnsupportedError("UI Automation initialization failed") from exc

    def _initialize_client(self, client: Any) -> None:
        cache = client.CreateCacheRequest()
        cache.TreeScope = static.TreeScope_Element
        for prop in (
            static.UIA_RuntimeIdPropertyId, static.UIA_AutomationIdPropertyId, static.UIA_NamePropertyId,
            static.UIA_ControlTypePropertyId, static.UIA_BoundingRectanglePropertyId,
            static.UIA_IsEnabledPropertyId, static.UIA_IsOffscreenPropertyId, static.UIA_IsPasswordPropertyId,
            static.UIA_ProcessIdPropertyId, static.UIA_NativeWindowHandlePropertyId,
            static.UIA_IsKeyboardFocusablePropertyId, static.UIA_IsInvokePatternAvailablePropertyId,
        ):
            cache.AddProperty(prop)
        self._type_names = static.CONTROL_TYPE_NAMES
        self._runtime_id = static.UIA_RuntimeIdPropertyId
        self._walker = client.ControlViewWalker
        if not self._walker:
            raise _UiaUnsupportedError("No UI Automation walker")
        self._not_supported = client.ReservedNotSupportedValue
        self._cache = cache
        self._client = client

    @staticmethod
    def window_pid(hwnd: int) -> int:
        """Cheap Win32-only check before rejecting a potentially recycled HWND."""
        pid = ctypes.c_ulong()
        ctypes.WinDLL("user32").GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        return pid.value

    def window_info(self, hwnd: int) -> _WindowKey:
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
        title = ""
        if hwnd:
            handle = ctypes.c_void_p(hwnd)
            length = user32.GetWindowTextLengthW(handle)
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(handle, buffer, len(buffer))
            title = buffer.value
        return hwnd, pid.value, title

    def integrity_status(self, pid: int) -> _Integrity:
        return _integrity_status(pid)

    def is_explorer_window(self, hwnd: int, pid: int) -> bool:
        if hwnd <= 0 or pid <= 0:
            return False
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            name = ctypes.create_unicode_buffer(256)
            if (not user32.GetClassNameW(ctypes.c_void_p(hwnd), name, len(name))
                    or name.value not in {"CabinetWClass", "ExploreWClass"}):
                return False
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            path = ctypes.create_unicode_buffer(32768)
            get_dir = getattr(kernel32, "GetSystemWindowsDirectoryW", None)
            if get_dir is None:
                windows_dir = os.environ.get("SystemRoot", "")
            else:
                if not 0 < get_dir(path, len(path)) < len(path):
                    return False
                windows_dir = path.value
            if not windows_dir:
                return False
            kernel32.OpenProcess.restype = ctypes.c_void_p
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                size = ctypes.c_ulong(len(path))
                if not kernel32.QueryFullProcessImageNameW(ctypes.c_void_p(handle), 0, path, ctypes.byref(size)):
                    return False
                return os.path.normcase(path.value) == os.path.normcase(os.path.join(windows_dir, "explorer.exe"))
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
            return False

    def _timeouts(self, remaining_ms: int) -> None:
        # IUIAutomation2 rejects either property below 50 ms (E_INVALIDARG).
        # The caller's absolute deadline still wins, even during a native call.
        try:
            self._client.ConnectionTimeout = min(100, max(50, remaining_ms // 2))
            self._client.TransactionTimeout = max(50, remaining_ms)
        except Exception as exc:
            if isinstance(exc, CancelledError) or _failure(exc) in {"timeout", "blocked_integrity"}:
                raise
            raise _UiaUnsupportedError("UI Automation timeout configuration failed") from exc

    def _cached(self, remaining_ms: _RemainingMs, method: Callable, *args: Any) -> Any:
        self._timeouts(remaining_ms())
        remaining_ms()
        try:
            element = method(*args, self._cache)
        finally:
            remaining_ms()
        return element or None  # comtypes returns falsey null pointers.

    def root(self, hwnd: int, remaining_ms: _RemainingMs) -> Any:
        if self._client is None:
            self._connect()
        remaining_ms()
        return self._cached(remaining_ms, self._client.ElementFromHandleBuildCache, hwnd)

    def children(self, parent: Any, remaining_ms: _RemainingMs) -> Iterator[Any]:
        child = self._cached(remaining_ms, self._walker.GetFirstChildElementBuildCache, parent)
        while child is not None:
            yield child
            child = self._cached(remaining_ms, self._walker.GetNextSiblingElementBuildCache, child)

    def element_from_point(self, x: int, y: int, remaining_ms: _RemainingMs) -> Any:
        if self._client is None:
            self._connect()
        remaining_ms()
        return self._cached(remaining_ms, self._client.ElementFromPointBuildCache, POINT(x, y))

    def parent(self, element: Any, remaining_ms: _RemainingMs) -> Any:
        return self._cached(remaining_ms, self._walker.GetParentElementBuildCache, element)

    def identity(self, element: Any) -> tuple[int, int]:
        return int(element.CachedNativeWindowHandle or 0), int(element.CachedProcessId)

    def container(self, element: Any) -> tuple[tuple[int, ...], str]:
        kind = int(element.CachedControlType)
        runtime = element.GetCachedPropertyValue(self._runtime_id)
        return (tuple(int(part) for part in runtime or ()),
                f"{self._type_names.get(kind, str(kind))}:{element.CachedAutomationId or ''}")

    def candidate(self, element: Any) -> ControlCandidate | None:
        password = bool(element.CachedIsPassword)
        rect = element.CachedBoundingRectangle
        bounds = rect.left, rect.top, rect.right, rect.bottom
        if (any(type(v) is not int for v in bounds)
                or bounds[2] <= bounds[0] or bounds[3] <= bounds[1]):
            return None
        kind = int(element.CachedControlType)
        runtime = element.GetCachedPropertyValue(self._runtime_id)
        return ControlCandidate(
            tuple(int(part) for part in runtime or ()),
            str(element.CachedAutomationId or ""),
            _PASSWORD if password else str(element.CachedName or ""),
            self._type_names.get(kind, str(kind)),
            Rect(*bounds),
            bool(element.CachedIsEnabled), bool(element.CachedIsOffscreen), password,
            is_keyboard_focusable=False if password else bool(element.CachedIsKeyboardFocusable),
            is_invokable=False if password else bool(
                element.GetCachedPropertyValue(static.UIA_IsInvokePatternAvailablePropertyId)
            ),
        )

    def _live_prop(self, element: Any, prop_id: int, remaining_ms: _RemainingMs) -> tuple[bool, Any]:
        """Reject UIA defaults and both representations of the unsupported sentinel."""
        try:
            remaining_ms()
            value = element.GetCurrentPropertyValueEx(prop_id, 1)
            check_ns = getattr(self._client, "CheckNotSupported", None)
            if callable(check_ns) and check_ns(value):
                return False, None
            ns = getattr(self, "_not_supported", None)
            if ns is None:
                ns = getattr(self._client, "ReservedNotSupportedValue", None)
            if ns is not None and value is ns:
                return False, None
            if ns is not None and hasattr(self, "_com"):
                unknown = ctypes.POINTER(self._com.IUnknown)
                if (isinstance(value, unknown) and isinstance(ns, unknown)
                        and ctypes.cast(value, ctypes.c_void_p).value == ctypes.cast(ns, ctypes.c_void_p).value):
                    return False, None
            return True, value
        except Exception as exc:
            if isinstance(exc, CancelledError) or _failure(exc) in {"timeout", "blocked_integrity"}:
                raise
            return False, None

    def item_display_value(self, element: Any, remaining_ms: _RemainingMs, *, expected_pid: int) -> str:
        """Only the row binder may request this uncached Explorer column value."""
        if type(expected_pid) is not int or expected_pid <= 0:
            return ""

        def flag(value: Any, expected: bool) -> bool:
            return value is expected or (type(value) is int and value == int(expected))

        def live(prop_id: int) -> Any:
            supported, value = self._live_prop(element, prop_id, remaining_ms)
            return value if supported else None

        try:
            remaining_ms()
            self._timeouts(remaining_ms())
            if not flag(element.CachedIsPassword, False):
                return ""
            pid = live(static.UIA_ProcessIdPropertyId)
            if type(pid) is not int or pid != expected_pid or not flag(live(static.UIA_IsPasswordPropertyId), False):
                return ""
            control_type = live(static.UIA_ControlTypePropertyId)
            if (type(control_type) is not int or control_type != 50004
                    or live(static.UIA_AutomationIdPropertyId) != _ITEM_NAME
                    or not flag(live(static.UIA_IsEnabledPropertyId), True)
                    or not flag(live(static.UIA_IsOffscreenPropertyId), False)
                    or not flag(live(static.UIA_IsKeyboardFocusablePropertyId), False)
                    or not flag(live(static.UIA_HasKeyboardFocusPropertyId), False)):
                return ""
            readonly = live(static.UIA_ValueIsReadOnlyPropertyId)
            # Explorer's F2-renamable Name cell reports writable even outside rename mode.
            if not flag(readonly, True) and not (
                flag(readonly, False) and live(static.UIA_ClassNamePropertyId) == "UIProperty"
                and live(static.UIA_FrameworkIdPropertyId) == "DirectUI"
            ):
                return ""
            value = live(static.UIA_ValueValuePropertyId)
            remaining_ms()
            return value if isinstance(value, str) else ""
        except Exception as exc:
            if isinstance(exc, CancelledError) or _failure(exc) in {"timeout", "blocked_integrity"}:
                raise
            return ""


@dataclass(frozen=True)
class _Limits:
    depth: int
    candidates: int
    visited: int

    def capped(self, depth: int | None, candidates: int | None, visited: int | None) -> _Limits:
        def cap(value: int | None, ceiling: int) -> int:
            return ceiling if value is None else max(0, min(value, ceiling))

        return _Limits(cap(depth, self.depth), cap(candidates, self.candidates), cap(visited, self.visited))


@dataclass
class _Request:
    request_id: int
    hwnd: int
    limits: _Limits
    clock: Callable[[], float]
    started: float
    deadline: float
    wall_deadline: float
    generation: int
    point: tuple[ControlCandidate, int, int] | None = None
    fresh: bool = False
    future: Future[SnapshotResult | RevalidateResult] = field(default_factory=Future)
    window: _WindowKey | None = None
    visited: int = 0
    stats: DropStats = field(default_factory=DropStats)
    startup_failed: bool = False
    skipped_branch: bool = False
    outcome_gate: SnapshotOutcomeGate | None = None

    def remaining(self) -> float:
        # Enforce wall time even when a test clock stands still.
        return min(self.wall_deadline - time.perf_counter(), self.deadline - self.clock())

    def check(self) -> int:
        if self.future.cancelled():
            raise CancelledError
        remaining = self.remaining()
        if remaining <= 0:
            raise TimeoutError
        return math.ceil(remaining * 1000)

    def elapsed(self) -> float:
        return max(0.0, (self.deadline - self.started - self.remaining()) * 1000)

    def snapshot(
        self, status: Tier0Status, candidates: tuple[ControlCandidate, ...] = (), *,
        truncated: bool = False, error: str | None = None, cached: bool = False,
    ) -> SnapshotResult:
        truncated = truncated or status == "timeout"
        return SnapshotResult(
            status, self.hwnd, candidates, self.visited, truncated,
            self.elapsed(), error, self.request_id,
            replace(self.stats, budget_hit=True) if status == "timeout" else self.stats, cached,
            self.skipped_branch or truncated,
        )

    def failure(self, status: Tier0Status, error: str | None = None) -> SnapshotResult | RevalidateResult:
        if self.point is not None:
            return RevalidateResult(cast(RevalidateStatus, status), error=error,
                                    elapsed_ms=self.elapsed(), request_id=self.request_id)
        return self.snapshot(status, error=error)


def _failure(exc: Exception) -> Tier0Status:
    if isinstance(exc, _UiaUnsupportedError):
        return "unsupported"
    code = getattr(exc, "hresult", None) or getattr(exc, "winerror", 0) or 0
    code = code & 0xFFFFFFFF if isinstance(code, int) else 0
    if isinstance(exc, PermissionError) or code in (5, 0x80070005):
        return "blocked_integrity"
    if isinstance(exc, TimeoutError) or code in (1460, 0x800705B4, 0x8001011F, 0x80131505):
        return "timeout"
    if isinstance(exc, ImportError):
        return "unavailable"
    return "error"


def _normalize(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _match(cand: ControlCandidate, live: tuple[ControlCandidate, ...]) -> RevalidateResult:
    limit = max(0.5 * max(cand.rect.width, cand.rect.height), 40.0)

    def drift(item: ControlCandidate) -> float:
        return math.dist(cand.rect.center, item.rect.center)

    name = _normalize(cand.name)
    if cand.runtime_id:
        kind = "runtime_id"
        matches = [item for item in live if item.runtime_id == cand.runtime_id]
    else:
        if not cand.parent_runtime_id:
            return RevalidateResult("missing")
        siblings = [
            item for item in live
            if item.parent_runtime_id and item.parent_runtime_id == cand.parent_runtime_id
            and item.parent_key == cand.parent_key
            and item.control_type == cand.control_type
        ]
        if cand.automation_id:
            kind = "automation_id"
            matches = [item for item in siblings if item.automation_id == cand.automation_id]
        else:
            kind = "name+nearby"
            matches = [
                item for item in siblings if name and not cand.is_password and not item.is_password
                and _normalize(item.name) == name
            ]
    if not matches:
        return RevalidateResult("missing")
    if len(matches) != 1:
        return RevalidateResult("ambiguous")
    item = matches[0]
    distance = drift(item)
    status: RevalidateStatus = "ok"
    if cand.hwnd and item.hwnd != cand.hwnd:
        status = "missing"
    elif item.is_password or cand.is_password or item.control_type != cand.control_type or item.is_offscreen:
        status = "identity_mismatch"
    elif _normalize(item.name) != name:
        status = "renamed"
    elif not item.is_enabled:
        status = "disabled"
    elif distance > limit:
        status = "drifted"
    return RevalidateResult(status, item, kind, distance)


@dataclass
class _Level:
    children: Iterator[Any]
    parent_id: tuple[int, ...]
    parent_key: str
    row_index: int | None = None
    row_bounds: Rect | None = None
    sibling_rids: set[tuple[int, ...]] = field(default_factory=set)
    item_name_display_count: int = 0
    valid_labels: list[tuple[ControlCandidate, int, int | None]] = field(default_factory=list)
    deferred_display_labels: list[tuple[ControlCandidate, Any, int, int | None]] = field(default_factory=list)
    children_known: bool = True

    def consider_label(
        self, child: ControlCandidate, element: Any, elem_pid: int, candidates: list[ControlCandidate],
    ) -> None:
        if self.row_index is None or self.row_bounds is None:
            return
        display = child.automation_id == _ITEM_NAME
        self.item_name_display_count += int(display)
        if (not child.runtime_id or child.is_password or child.is_offscreen or not child.is_enabled
                or child.is_keyboard_focusable or child.is_invokable
                or not child.rect.is_valid() or not self.row_bounds.contains(child.rect)):
            return
        display_edit = display and child.control_type == "Edit"
        if not display_edit and child.control_type != "Text":
            return
        index = len(candidates) if child.name.strip() else None
        if _normalize(child.name) == _normalize(candidates[self.row_index].name):
            self.valid_labels.append((child, elem_pid, index))
        elif display_edit:
            self.deferred_display_labels.append((child, element, elem_pid, index))

    def finish(
        self, candidates: list[ControlCandidate], backend: _UiaComBackend, req: _Request,
        verified_explorer_pid: int | None,
    ) -> None:
        try:
            if self.row_index is None or not self.children_known or self.item_name_display_count > 1:
                return
            row = candidates[self.row_index]
            if self.valid_labels:
                if len(self.valid_labels) != 1 or self.deferred_display_labels:
                    return
                label, elem_pid, index = self.valid_labels[0]
                if verified_explorer_pid is not None and elem_pid != verified_explorer_pid:
                    return
            elif len(self.deferred_display_labels) == 1 and self.item_name_display_count == 1:
                label, element, elem_pid, index = self.deferred_display_labels[0]
                if verified_explorer_pid is None or verified_explorer_pid <= 0 or elem_pid != verified_explorer_pid:
                    return
                read = getattr(backend, "item_display_value", None)
                if not callable(read):
                    return
                req.check()
                value = read(element, req.check, expected_pid=verified_explorer_pid)
                req.check()
                if not isinstance(value, str) or _normalize(value) != _normalize(row.name):
                    return
            else:
                return
            candidates[self.row_index] = replace(
                row, rect=label.rect, primary_label_runtime_id=label.runtime_id,
                primary_label_automation_id=label.automation_id,
            )
            if (index is not None and 0 <= index < len(candidates)
                    and candidates[index].runtime_id == label.runtime_id):
                candidates.pop(index)
        finally:
            self.deferred_display_labels.clear()


def _collect(
    backend: _UiaComBackend, req: _Request, allowed: Callable[[int, int], bool], verified_explorer_pid: int | None,
) -> SnapshotResult:
    """Walk one lazy sibling iterator per level. Never pull past any limit."""
    limits = req.limits
    if not (limits.depth and limits.candidates and limits.visited):
        req.skipped_branch = True
        return req.snapshot("empty_tree", truncated=True)
    root = backend.root(req.hwnd, req.check)
    req.check()
    if root is None or not allowed(*backend.identity(root)):
        return req.snapshot("unknown_integrity" if req.stats.dropped_pid_unknown else "empty_tree")
    candidates: list[ControlCandidate] = []
    parent_id, parent_key = backend.container(root)
    stack = [_Level(backend.children(root, req.check), parent_id, parent_key)]
    ancestor_rids: set[tuple[int, ...]] = {parent_id} if parent_id else set()
    cycle_truncated = False
    try:
        while stack:
            req.check()
            if (len(stack) > limits.depth or req.visited >= limits.visited
                    or len(candidates) >= limits.candidates):
                break
            level = stack[-1]
            element = next(level.children, None)
            req.check()
            if element is None:
                level.finish(candidates, backend, req, verified_explorer_pid)
                ancestor_rids.discard(stack.pop().parent_id)
                continue
            req.visited += 1
            native_hwnd, elem_pid = backend.identity(element)
            if not allowed(native_hwnd, elem_pid):
                for active in stack:
                    active.children_known = False
                continue
            req.check()
            cand = backend.candidate(element)
            req.check()
            if cand is None or not cand.runtime_id:
                rid, key = backend.container(element)
            else:
                rid, key = cand.runtime_id, f"{cand.control_type}:{cand.automation_id}"
            if rid:
                if rid in level.sibling_rids or rid in ancestor_rids:
                    cycle_truncated = req.skipped_branch = True
                    for active in stack:
                        active.children_known = False
                    level.deferred_display_labels.clear()
                    ancestor_rids.discard(stack.pop().parent_id)
                    continue
                level.sibling_rids.add(rid)

            row_index: int | None = None
            row_bounds: Rect | None = None
            stats = req.stats
            if cand is None:
                # Even a zero-area child can disprove uniqueness of the Name column.
                level.item_name_display_count += int(key.partition(":")[2] == _ITEM_NAME)
            else:
                level.consider_label(cand, element, elem_pid, candidates)
            if cand is None or not cand.rect.is_valid():
                req.stats = replace(stats, dropped_zero_rect=stats.dropped_zero_rect + 1)
            elif cand.is_offscreen:
                req.stats = replace(stats, dropped_offscreen=stats.dropped_offscreen + 1)
            elif cand.control_type in _STRUCTURAL:
                req.stats = replace(stats, dropped_control_type=stats.dropped_control_type + 1)
            elif not cand.is_password and not cand.name.strip():
                req.stats = replace(stats, dropped_empty_name=stats.dropped_empty_name + 1)
            else:
                if cand.control_type in _ROWS and not cand.is_password:
                    row_index, row_bounds = len(candidates), cand.rect
                candidates.append(replace(cand, hwnd=req.hwnd, parent_runtime_id=level.parent_id,
                                          parent_key=level.parent_key))
            req.check()
            if (len(stack) >= limits.depth or req.visited >= limits.visited
                    or len(candidates) >= limits.candidates):
                break
            if rid:
                ancestor_rids.add(rid)
            stack.append(_Level(backend.children(element, req.check), rid, key, row_index, row_bounds))
    finally:
        for level in stack:
            level.deferred_display_labels.clear()
    truncated = bool(stack) or cycle_truncated
    req.skipped_branch |= truncated
    return req.snapshot("ok" if candidates else "empty_tree", tuple(candidates), truncated=truncated)


def _verify_point(
    backend: _UiaComBackend, req: _Request, allowed: Callable[[int, int], bool],
    cand: ControlCandidate, x: int, y: int,
) -> RevalidateStatus:
    if not cand.runtime_id and not cand.parent_runtime_id:
        return "missing"
    if ((cand.hwnd and cand.hwnd != req.hwnd) or (not cand.runtime_id and not cand.hwnd)
            or cand.is_password or not cand.is_enabled or cand.is_offscreen):
        return "identity_mismatch"
    if not (cand.rect.left <= x < cand.rect.right and cand.rect.top <= y < cand.rect.bottom):
        return "drifted"

    window_proven = False

    def safe(element: Any) -> bool:
        nonlocal window_proven
        req.check()
        if element is None:
            return False
        native, pid = backend.identity(element)
        if not allowed(native, pid):
            return False
        if native and native != req.hwnd:
            from freefall._win32 import root_window

            if root_window(native) != req.hwnd:
                return False
        if native:
            window_proven = True
        return True

    element = backend.element_from_point(x, y, req.check)
    for depth in range(2):  # Direct hit, or the immediate parent of a snapshot-bound row label.
        if not safe(element):
            if req.stats.dropped_pid_unknown:
                return "unknown_integrity"
            return "identity_mismatch" if depth else "missing"
        item = backend.candidate(element)
        req.check()
        if item is None or item.is_password or item.is_offscreen or (item.hwnd and item.hwnd != req.hwnd):
            return "identity_mismatch"
        inside = item.rect.left <= x < item.rect.right and item.rect.top <= y < item.rect.bottom
        if cand.runtime_id:
            matched = item.runtime_id == cand.runtime_id
        else:
            matched = item.control_type == cand.control_type and (
                item.automation_id == cand.automation_id if cand.automation_id
                else bool(_normalize(cand.name)) and _normalize(item.name) == _normalize(cand.name)
            )
        if matched:
            if item.control_type != cand.control_type or _normalize(item.name) != _normalize(cand.name):
                return "identity_mismatch"
            if not inside:
                return "drifted"
            if not cand.runtime_id:
                if depth:
                    return "identity_mismatch"  # Weak proof would require another parent step.
                parent = backend.parent(element, req.check)
                if not safe(parent):
                    return "unknown_integrity" if req.stats.dropped_pid_unknown else "missing"
                parent_rid, parent_key = backend.container(parent)
                if not parent_rid or (parent_rid, parent_key) != (cand.parent_runtime_id, cand.parent_key):
                    return "missing"
                # A windowless UIA fragment can share a name and parent key with
                # another window. Require an actual HWND in the bounded chain.
                for _ in range(7):
                    if window_proven:
                        break
                    parent = backend.parent(parent, req.check)
                    if not safe(parent):
                        return "unknown_integrity" if req.stats.dropped_pid_unknown else "missing"
                if not window_proven:
                    return "missing"
            return "ok" if item.is_enabled else "disabled"

        if not (
            depth == 0 and cand.control_type in _ROWS and bool(cand.primary_label_runtime_id)
            and item.runtime_id == cand.primary_label_runtime_id and item.control_type in {"Text", "Edit"}
            and item.is_enabled and inside and not item.is_keyboard_focusable and not item.is_invokable
        ):
            return "identity_mismatch"
        element = backend.parent(element, req.check)
    return "identity_mismatch"


@dataclass
class _Breaker:
    failures: int = 0
    open_until: float | None = None

    def record(self, failed: bool, success: bool, now: float, threshold: int, cooldown: float) -> None:
        if failed:
            self.failures += 1
        else:
            self.failures = 0
        if self.failures >= threshold or (self.open_until is not None and not success):
            self.open_until = now + cooldown
        else:
            self.open_until = None


class Tier0Provider:
    """One MTA slot, with separate window budget and worker health breakers."""

    def __init__(
        self, *, backend: _UiaComBackend | None = None, self_hwnds: Iterable[int] = (),
        max_depth: int = 30, max_candidates: int = 400, max_visited: int = 3000,
        default_budget_ms: int = 400, failure_threshold: int = 3, cooldown_s: float = 15.0,
        negative_cache_ttl_s: float = 20.0, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = _Limits(MAX_DEPTH, MAX_CANDIDATES, MAX_VISITED).capped(
            max_depth, max_candidates, max_visited,
        )
        self._budget_ms = min(MAX_BUDGET_MS, max(0, default_budget_ms))
        self._threshold = max(1, failure_threshold)
        self._cooldown = max(0.0, cooldown_s)
        self._clock = clock
        self._excluded = frozenset(self_hwnds) - {0}
        self._ttl = max(0.0, min(negative_cache_ttl_s, 300.0))
        self._negative: OrderedDict[_WindowKey, float] = OrderedDict()
        self._slot = threading.Condition()
        self._active: _Request | None = None
        self._closed = False
        self._generation = self._last_id = 0
        self._worker_breaker = _Breaker()
        self._windows: OrderedDict[tuple[int, int], _Breaker] = OrderedDict()
        self._window_pid = (_RealUiaComBackend.window_pid if backend is None
                            else getattr(backend, "window_pid", None))
        self._thread = threading.Thread(
            target=self._worker, args=(backend,), name="Freefall-UIA-MTA", daemon=True,
        )
        self._thread.start()

    def __enter__(self) -> Tier0Provider:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    @property
    def generation(self) -> int:
        with self._slot:
            return self._generation

    def cancel(self) -> int:
        with self._slot:
            self._generation += 1
            if self._active is not None:
                self._active.future.cancel()
            self._slot.notify_all()
            return self._generation

    def close(self, timeout_s: float = 1.0) -> None:
        with self._slot:
            if not self._closed:
                self._closed = True
                self.cancel()
        self._thread.join(max(0.0, timeout_s))

    def _window_breaker(self, hwnd: int, pid: int) -> _Breaker:
        # Under _slot. Retire the old process even if its cooldown has not expired.
        key = (hwnd, pid)
        if key not in self._windows:
            for old in tuple(self._windows):
                if old[0] == hwnd:
                    del self._windows[old]
            self._windows[key] = _Breaker()
            if len(self._windows) > 64:
                self._windows.popitem(last=False)
        self._windows.move_to_end(key)
        return self._windows[key]

    def _execute(self, backend: _UiaComBackend, req: _Request) -> SnapshotResult | RevalidateResult:
        checked: set[int] = set()
        own_pid = os.getpid()

        def allowed(hwnd: int, pid: int) -> bool:
            req.check()
            if pid == own_pid or hwnd in self._excluded:
                req.skipped_branch = True
                return False
            if pid not in checked:
                status = backend.integrity_status(pid) if pid > 0 else "unknown"
                if status != "allowed":
                    req.skipped_branch = True
                    if status == "blocked_integrity":
                        raise PermissionError("UIA blocked by window integrity")
                    req.stats = replace(req.stats, dropped_pid_unknown=req.stats.dropped_pid_unknown + 1)
                    return False
                checked.add(pid)
            return True

        req.check()
        if req.hwnd in self._excluded:
            req.skipped_branch = True
            return req.failure("unavailable") if req.point else req.snapshot("empty_tree")
        info = backend.window_info(req.hwnd)
        req.hwnd, pid = info[:2]
        req.window = (req.hwnd, pid, info[2] if len(info) == 3 else "")
        if req.hwnd in self._excluded:
            req.skipped_branch = True
            return req.failure("unavailable") if req.point else req.snapshot("empty_tree")
        if not req.hwnd or pid <= 0:
            req.skipped_branch = True
            req.stats = replace(req.stats, dropped_pid_unknown=req.stats.dropped_pid_unknown + 1)
            return req.failure("unknown_integrity")
        if not allowed(req.hwnd, pid):
            if req.stats.dropped_pid_unknown:
                return req.failure("unknown_integrity")
            return req.failure("unavailable") if req.point else req.snapshot("empty_tree")
        with self._slot:
            req.check()
            breaker = self._window_breaker(req.hwnd, pid)
            if breaker.open_until is not None:
                if self._clock() < breaker.open_until:
                    return req.failure("circuit_open")
                req.fresh = True  # half-open probes must actually reach UIA
        if req.point is not None:
            status = _verify_point(backend, req, allowed, *req.point)
            if status not in SAFETY_VETO_STATUSES:
                req.check()
            return RevalidateResult(status, req.point[0] if status == "ok" else None,
                                    elapsed_ms=req.elapsed(), request_id=req.request_id)
        if not req.fresh and self._ttl and self._negative.get(req.window, -math.inf) > self._clock():
            return req.snapshot("empty_tree", cached=True)
        check_explorer = getattr(backend, "is_explorer_window", None)
        is_explorer = bool(check_explorer(req.hwnd, pid)) if callable(check_explorer) else False
        verified_explorer_pid: int | None = pid if is_explorer and pid > 0 else None
        req.check()
        return _collect(backend, req, allowed, verified_explorer_pid)

    def _worker(self, backend: _UiaComBackend | None) -> None:
        if backend is None:
            backend = _RealUiaComBackend()
        startup_error = None
        startup_status: Tier0Status = "unavailable"
        try:
            backend.co_initialize_ex(_COINIT_MULTITHREADED)
        except Exception as exc:
            startup_error = type(exc).__name__
            if not isinstance(exc, ImportError):
                startup_status = "unsupported"
        try:
            while True:
                with self._slot:
                    self._slot.wait_for(lambda: self._closed or self._active is not None)
                    if self._closed:
                        return
                    req = self._active
                    assert req is not None
                try:
                    req.startup_failed = startup_error is not None
                    result = (req.failure(startup_status, startup_error) if startup_error
                              else self._execute(backend, req))
                except Exception as exc:
                    # Never hand exceptions or their apartment-local frames to a caller.
                    req.startup_failed = isinstance(exc, _UiaUnsupportedError)
                    result = req.failure(_failure(exc), type(exc).__name__)
                if req.outcome_gate is not None and result.status in SAFETY_VETO_STATUSES:
                    req.outcome_gate.publish_veto(result.status)
                with self._slot:
                    if req.generation != self._generation or req.future.cancelled():
                        self._active = None
                        self._slot.notify_all()
                        continue
                    req.future.set_result(result)
                    # Caller commits breaker/cache state before admitting another request.
                    self._slot.wait_for(lambda: self._closed or self._active is not req)
        finally:
            if startup_error is None:
                backend.co_uninitialize()

    def _record(
        self, req: _Request, result: SnapshotResult | RevalidateResult, *, hung: bool,
    ) -> None:
        if result.status == "circuit_open":
            return  # A rejected request neither extends nor resets the cooldown.
        now = self._clock()
        success = result.status in {"ok", "empty_tree"}
        worker_fault = hung or req.startup_failed
        self._worker_breaker.record(worker_fault, not worker_fault, now, self._threshold, self._cooldown)
        window = self._windows.get(req.window[:2]) if req.window else None
        if window is not None and not req.startup_failed:
            # After resolving the window, a hung call consumes both budgets.
            window.record(result.status == "timeout", success, now, self._threshold, self._cooldown)
        if self._ttl and req.window and isinstance(result, SnapshotResult):
            if (result.status == "empty_tree" and not result.truncated and result.visited_nodes > 0
                    and not result.candidates and result.drop_stats.dropped_pid_unknown == 0
                    and not result.negative_cache_hit and not result.skipped_branch):
                self._negative[req.window] = self._clock() + self._ttl
                self._negative.move_to_end(req.window)
                if len(self._negative) > 64:
                    self._negative.popitem(last=False)
            elif result.status == "ok":
                self._negative.pop(req.window, None)

    def _dispatch(
        self, hwnd: int, budget_ms: int, deadline: float | None, generation: int | None,
        limits: _Limits, *, point: tuple[ControlCandidate, int, int] | None = None, fresh: bool = False,
        outcome_gate: SnapshotOutcomeGate | None = None,
    ) -> SnapshotResult | RevalidateResult:
        wall_start = time.perf_counter()
        started = self._clock()
        end = started + max(0, min(budget_ms, self._budget_ms)) / 1000
        if deadline is not None:
            end = min(end, deadline) if math.isfinite(deadline) else started
        with self._slot:
            self._last_id += 1
            req = _Request(self._last_id, hwnd, limits, self._clock, started, end,
                           wall_start + (end - started), self._generation, point, fresh, outcome_gate=outcome_gate)
            if self._closed:
                return req.failure("unavailable", "Provider closed")
            if generation is not None and generation != self._generation:
                return req.failure("cancelled")
            if deadline is not None and (not math.isfinite(deadline) or self._clock() >= deadline):
                return req.failure("timeout")
            until = self._worker_breaker.open_until
            if until is not None and (started < until or self._active is not None):
                return req.failure("circuit_open")
            if until is not None:
                req.fresh = True
            # A cached HWND alone is insufficient. Backends without an independent
            # PID lookup resolve it on the MTA before any COM operation.
            if hwnd and hwnd not in self._excluded:
                for (known, pid), breaker in self._windows.items():
                    if known != hwnd or breaker.open_until is None:
                        continue
                    if self._active is not None and self._active.hwnd == hwnd:
                        return req.failure("circuit_open")
                    if started < breaker.open_until and self._window_pid is not None:
                        try:
                            if self._window_pid(hwnd) == pid:
                                return req.failure("circuit_open")
                        except OSError:
                            pass  # Recheck window identity on the worker.
                    break
            if self._active is not None:
                return req.failure("busy")
            if req.remaining() <= 0:
                return req.failure("timeout")
            self._active = req
            self._slot.notify_all()
        try:
            result = req.future.result(timeout=max(0, req.remaining()))
        except (TimeoutError, CancelledError):
            result = req.failure("timeout")
        with self._slot:
            # A native call cannot be interrupted. It keeps the slot until it exits.
            hung = not req.future.done()
            if hung:
                req.future.cancel()
            elif not req.future.cancelled():
                if result.status == "timeout":
                    # Completion may have won the slot between the wait timeout and this lock.
                    result = req.future.result()
                if self._active is req:
                    self._active = None
                    self._slot.notify_all()
            if req.generation != self._generation:
                return req.failure("cancelled")
            if req.remaining() <= 0 and result.status not in SAFETY_VETO_STATUSES:
                result = req.failure("timeout")
            if req.outcome_gate is not None and result.status in SAFETY_VETO_STATUSES:
                req.outcome_gate.publish_veto(result.status)
            self._record(req, result, hung=hung)
            return result

    def snapshot(
        self, hwnd: int, budget_ms: int = 400, *, max_depth: int | None = None,
        max_candidates: int | None = None, max_visited: int | None = None,
        deadline: float | None = None, generation: int | None = None, _fresh: bool = False,
        outcome_gate: SnapshotOutcomeGate | None = None,
    ) -> SnapshotResult:
        limits = self._limits.capped(max_depth, max_candidates, max_visited)
        return cast(SnapshotResult, self._dispatch(
            hwnd, budget_ms, deadline, generation, limits, fresh=_fresh, outcome_gate=outcome_gate,
        ))

    def revalidate(
        self, cand: ControlCandidate, hwnd: int = 0, budget_ms: int = 150, *,
        deadline: float | None = None, generation: int | None = None,
    ) -> RevalidateResult:
        """Never infer identity from a cached miss or a partially traversed tree."""
        started = self._clock()
        if generation is None:
            generation = self.generation
        snap = self.snapshot(hwnd, budget_ms, deadline=deadline, generation=generation, _fresh=True)
        if snap.status not in ("ok", "empty_tree"):
            result = RevalidateResult(cast(RevalidateStatus, snap.status), error=snap.error)
        elif snap.truncated:
            result = RevalidateResult("incomplete")
        elif cand.hwnd and snap.hwnd != cand.hwnd:
            result = RevalidateResult("missing")
        else:
            result = _match(cand, snap.candidates)
        now = self._clock()
        if generation != self.generation:
            result = RevalidateResult("cancelled")
        elif result.status == "ok" and (now >= started + min(budget_ms, self._budget_ms) / 1000
                                       or (deadline is not None and now >= deadline)):
            result = RevalidateResult("timeout")
        return replace(result, elapsed_ms=max(snap.elapsed_ms, (now - started) * 1000),
                       request_id=snap.request_id)

    def verify_point(
        self, cand: ControlCandidate, x: int, y: int, *, hwnd: int = 0, budget_ms: int = 80,
        deadline: float | None = None, generation: int | None = None,
    ) -> RevalidateResult:
        return cast(RevalidateResult, self._dispatch(
            hwnd, budget_ms, deadline, generation, self._limits, point=(cand, x, y),
        ))
