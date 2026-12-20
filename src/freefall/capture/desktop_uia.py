"""Native Windows UI Automation (IUIAutomation COM) desktop icon locator.

Queries the desktop SysListView32 (FolderView) directly via documented COM
interfaces using ElementFromHandleBuildCache (TreeScope = Element | Children)
so all visible icons are fetched in a single cross-process round-trip (~20 ms)
without screenshots, OCR, or cross-process memory reads (no VirtualAllocEx /
WriteProcessMemory).
"""
from __future__ import annotations

import ctypes
import difflib
import logging
import os
import re
import sys
import threading
import time
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager, suppress
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable, Sequence

_LOG = logging.getLogger(__name__)

# Standard frozen Windows UIA COM identifiers (UIAutomationClient.h).
_CLSID_CUI_AUTOMATION = uuid.UUID("FF48DBA4-60EF-4201-AA87-54103EEF594E")
_IID_IUI_AUTOMATION = uuid.UUID("30CBE57D-D9D0-452A-AB13-7AC5AC4825EE")
_CLSCTX_INPROC_SERVER = 0x1
_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = 0x80010106

_TREESCOPE_ELEMENT_AND_CHILDREN = 0x3  # TreeScope_Element (1) | TreeScope_Children (2)
_AUTOMATION_ELEMENT_MODE_NONE = 0x0

_UIA_BOUNDING_RECTANGLE_PROPERTY_ID = 30001
_UIA_CONTROL_TYPE_PROPERTY_ID = 30003
_UIA_NAME_PROPERTY_ID = 30005
_UIA_IS_OFFSCREEN_PROPERTY_ID = 30022
_UIA_LIST_ITEM_CONTROL_TYPE_ID = 50007

# Verified vtable indices from System32\UIAutomationCore.dll TypeLib.
_VT_RELEASE = 2
_VT_UIA_ELEMENT_FROM_HANDLE_BUILD_CACHE = 10
_VT_UIA_CREATE_CACHE_REQUEST = 20
_VT_CACHE_ADD_PROPERTY = 3
_VT_CACHE_PUT_TREE_SCOPE = 7
_VT_CACHE_PUT_ELEMENT_MODE = 11
_VT_ELEM_GET_CACHED_CHILDREN = 19
_VT_ELEM_CACHED_CONTROL_TYPE = 53
_VT_ELEM_CACHED_NAME = 55
_VT_ELEM_CACHED_IS_OFFSCREEN = 70
_VT_ELEM_CACHED_BOUNDING_RECT = 75
_VT_ARRAY_LENGTH = 3
_VT_ARRAY_GET_ELEMENT = 4

_DESKTOP_CLASSES = frozenset({"Progman", "WorkerW", "SHELLDLL_DefView", "SysListView32"})
_GA_ROOT = 2
_EXT_RE = re.compile(r"\.(?:lnk|url|exe)$", re.I)
_ENUM_WINDOWS_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM) if sys.platform == "win32" else None

_ICON_CACHE_TTL_S = 1.5
_ICON_CACHE_LOCK = threading.RLock()
_ICON_CACHE_GEN = 0
_ICON_CACHE_ENTRY: tuple[int, int, float, tuple[DesktopIcon, ...]] | None = None

Rect = tuple[int, int, int, int]


@dataclass(frozen=True)
class DesktopIcon:
    name: str
    bbox: Rect
    offscreen: bool = False

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bbox
        return (x1 + x2) // 2, (y1 + y2) // 2


@dataclass(frozen=True)
class DesktopIconMatch:
    query: str
    name: str
    bbox: Rect
    score: float
    match_type: str
    elapsed_ms: float = 0.0

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bbox
        return (x1 + x2) // 2, (y1 + y2) // 2


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: uuid.UUID) -> _GUID:
        return cls.from_buffer_copy(value.bytes_le)


def invalidate_desktop_icon_cache() -> None:
    global _ICON_CACHE_GEN, _ICON_CACHE_ENTRY
    with _ICON_CACHE_LOCK:
        _ICON_CACHE_GEN += 1
        _ICON_CACHE_ENTRY = None


def _com_method(ptr: ctypes.c_void_p, index: int, *argtypes: Any) -> Any:
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[index])


def _release_com(ptr: ctypes.c_void_p) -> None:
    if ptr.value:
        with suppress(Exception):
            _com_method(ptr, _VT_RELEASE)(ptr)
        ptr.value = None


@contextmanager
def _com_scope():
    if sys.platform != "win32":
        yield
        return
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    co_init = getattr(ole32, "CoInitializeEx", None)
    co_uninit = getattr(ole32, "CoUninitialize", None)
    if isinstance(co_init, ctypes._CFuncPtr):
        co_init.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        co_init.restype = ctypes.c_long
    if isinstance(co_uninit, ctypes._CFuncPtr):
        co_uninit.argtypes = []
        co_uninit.restype = None
    # Accept S_OK (0), S_FALSE (1), or RPC_E_CHANGED_MODE (0x80010106, reuse existing apartment).
    hr_u32 = int(ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)) & 0xFFFFFFFF
    if hr_u32 not in (0, 1, _RPC_E_CHANGED_MODE):
        raise OSError(hr_u32, "CoInitializeEx failed")
    try:
        yield
    finally:
        if hr_u32 in (0, 1):
            ole32.CoUninitialize()


def _desktop_user32():
    api = ctypes.WinDLL("user32", use_last_error=True)
    for name, argtypes, restype in (
        ("FindWindowW", [wintypes.LPCWSTR, wintypes.LPCWSTR], wintypes.HWND),
        ("FindWindowExW", [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR], wintypes.HWND),
        ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
        ("IsIconic", [wintypes.HWND], wintypes.BOOL),
        ("WindowFromPoint", [wintypes.POINT], wintypes.HWND),
        ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
        ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
        ("GetWindowLongW", [wintypes.HWND, ctypes.c_int], wintypes.LONG),
        *(
            (("EnumWindows", [_ENUM_WINDOWS_PROC, wintypes.LPARAM], wintypes.BOOL),)
            if _ENUM_WINDOWS_PROC is not None else ()
        ),
    ):
        fn = getattr(api, name, None)
        if isinstance(fn, ctypes._CFuncPtr):
            fn.argtypes = argtypes
            fn.restype = restype
    return api


def _class_name(api, hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    api.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def find_desktop_listview_hwnd() -> int:
    """Locate the desktop FolderView SysListView32 window under Progman or WorkerW."""
    if sys.platform != "win32":
        return 0
    from .._win32 import ensure_dpi_aware

    ensure_dpi_aware()
    api = _desktop_user32()
    progman = int(api.FindWindowW("Progman", None) or 0)
    if progman:
        defview = int(api.FindWindowExW(progman, None, "SHELLDLL_DefView", None) or 0)
        if defview:
            lv = int(api.FindWindowExW(defview, None, "SysListView32", None) or 0)
            if lv and api.IsWindowVisible(lv):
                return lv

    # On Windows 10/11 with wallpaper/WorkerW split, SHELLDLL_DefView moves under a WorkerW.
    worker = 0
    seen: set[int] = set()
    while True:
        worker = int(api.FindWindowExW(None, worker or None, "WorkerW", None) or 0)
        if not worker or worker in seen:
            break
        seen.add(worker)
        defview = int(api.FindWindowExW(worker, None, "SHELLDLL_DefView", None) or 0)
        if defview:
            lv = int(api.FindWindowExW(defview, None, "SysListView32", None) or 0)
            if lv and api.IsWindowVisible(lv):
                return lv
    return 0


def _query_desktop_icons_uia(hwnd: int) -> list[DesktopIcon]:
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    co_create = getattr(ole32, "CoCreateInstance", None)
    if isinstance(co_create, ctypes._CFuncPtr):
        co_create.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        co_create.restype = ctypes.c_long

    oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)
    sys_free = getattr(oleaut32, "SysFreeString", None)
    if isinstance(sys_free, ctypes._CFuncPtr):
        sys_free.argtypes = [ctypes.c_void_p]
        sys_free.restype = None

    clsid = _GUID.from_uuid(_CLSID_CUI_AUTOMATION)
    iid = _GUID.from_uuid(_IID_IUI_AUTOMATION)

    icons: list[DesktopIcon] = []
    with _com_scope(), ExitStack() as stack:
        uia = ctypes.c_void_p()
        stack.callback(_release_com, uia)
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, _CLSCTX_INPROC_SERVER,
            ctypes.byref(iid), ctypes.byref(uia),
        )
        if hr < 0 or not uia.value:
            raise OSError(hr, "CoCreateInstance(CUIAutomation) failed")

        cache_req = ctypes.c_void_p()
        stack.callback(_release_com, cache_req)
        hr = _com_method(uia, _VT_UIA_CREATE_CACHE_REQUEST, ctypes.POINTER(ctypes.c_void_p))(
            uia, ctypes.byref(cache_req),
        )
        if hr < 0 or not cache_req.value:
            raise OSError(hr, "IUIAutomation.CreateCacheRequest failed")

        add_prop = _com_method(cache_req, _VT_CACHE_ADD_PROPERTY, ctypes.c_int)
        for prop_id in (
            _UIA_NAME_PROPERTY_ID,
            _UIA_BOUNDING_RECTANGLE_PROPERTY_ID,
            _UIA_IS_OFFSCREEN_PROPERTY_ID,
            _UIA_CONTROL_TYPE_PROPERTY_ID,
        ):
            hr = add_prop(cache_req, prop_id)
            if hr < 0:
                raise OSError(hr, f"CacheRequest.AddProperty({prop_id}) failed")
        hr = _com_method(cache_req, _VT_CACHE_PUT_TREE_SCOPE, ctypes.c_int)(
            cache_req, _TREESCOPE_ELEMENT_AND_CHILDREN,
        )
        if hr < 0:
            raise OSError(hr, "CacheRequest.put_TreeScope failed")
        with suppress(Exception):
            _com_method(cache_req, _VT_CACHE_PUT_ELEMENT_MODE, ctypes.c_int)(
                cache_req, _AUTOMATION_ELEMENT_MODE_NONE,
            )

        # Single cross-process UIA round-trip: resolve list view + batch-cache all child items.
        list_elem = ctypes.c_void_p()
        stack.callback(_release_com, list_elem)
        hr = _com_method(
            uia, _VT_UIA_ELEMENT_FROM_HANDLE_BUILD_CACHE,
            wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(uia, wintypes.HWND(hwnd), cache_req, ctypes.byref(list_elem))
        if hr < 0 or not list_elem.value:
            raise OSError(hr, "IUIAutomation.ElementFromHandleBuildCache failed")

        arr = ctypes.c_void_p()
        stack.callback(_release_com, arr)
        hr = _com_method(list_elem, _VT_ELEM_GET_CACHED_CHILDREN, ctypes.POINTER(ctypes.c_void_p))(
            list_elem, ctypes.byref(arr),
        )
        if hr < 0 or not arr.value:
            return []

        length = ctypes.c_int(0)
        hr = _com_method(arr, _VT_ARRAY_LENGTH, ctypes.POINTER(ctypes.c_int))(arr, ctypes.byref(length))
        if hr < 0 or length.value <= 0:
            return []

        get_elem = _com_method(arr, _VT_ARRAY_GET_ELEMENT, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        for idx in range(length.value):
            elem = ctypes.c_void_p()
            try:
                if get_elem(arr, idx, ctypes.byref(elem)) < 0 or not elem.value:
                    continue
                ctype = ctypes.c_int(0)
                if (_com_method(elem, _VT_ELEM_CACHED_CONTROL_TYPE, ctypes.POINTER(ctypes.c_int))(
                        elem, ctypes.byref(ctype)) == 0
                        and ctype.value not in (0, _UIA_LIST_ITEM_CONTROL_TYPE_ID)):
                    continue
                offscreen = wintypes.BOOL(0)
                _com_method(elem, _VT_ELEM_CACHED_IS_OFFSCREEN, ctypes.POINTER(wintypes.BOOL))(
                    elem, ctypes.byref(offscreen),
                )
                if offscreen.value:
                    continue
                rect = wintypes.RECT()
                if _com_method(elem, _VT_ELEM_CACHED_BOUNDING_RECT, ctypes.POINTER(wintypes.RECT))(
                        elem, ctypes.byref(rect)) < 0:
                    continue
                if rect.right <= rect.left or rect.bottom <= rect.top:
                    continue
                bstr = ctypes.c_void_p()
                if _com_method(elem, _VT_ELEM_CACHED_NAME, ctypes.POINTER(ctypes.c_void_p))(
                        elem, ctypes.byref(bstr)) < 0 or not bstr.value:
                    continue
                try:
                    name = ctypes.wstring_at(bstr.value).strip()
                finally:
                    oleaut32.SysFreeString(bstr)
                if name:
                    icons.append(DesktopIcon(
                        name=name,
                        bbox=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                        offscreen=False,
                    ))
            finally:
                _release_com(elem)
    return icons


def list_desktop_icons(*, use_cache: bool = True) -> list[DesktopIcon]:
    """Enumerate visible desktop icons via native IUIAutomation (short TTL cached)."""
    global _ICON_CACHE_ENTRY
    if sys.platform != "win32":
        return []
    hwnd = find_desktop_listview_hwnd()
    if not hwnd:
        return []
    now = time.monotonic()
    with _ICON_CACHE_LOCK:
        gen = _ICON_CACHE_GEN
        if use_cache and _ICON_CACHE_ENTRY is not None:
            cached_hwnd, cached_gen, expires_at, cached_icons = _ICON_CACHE_ENTRY
            if cached_hwnd == hwnd and cached_gen == gen and now < expires_at:
                return list(cached_icons)

    icons = _query_desktop_icons_uia(hwnd)
    with _ICON_CACHE_LOCK:
        if use_cache and _ICON_CACHE_GEN == gen:
            _ICON_CACHE_ENTRY = (hwnd, gen, time.monotonic() + _ICON_CACHE_TTL_S, tuple(icons))
    return icons


def is_desktop_point_visible(
    x: int,
    y: int,
    *,
    exclude_rect: tuple[float, float, float, float] | None = None,
) -> bool:
    """Return True only when physical point (x, y) is not occluded by a non-desktop window."""
    if sys.platform != "win32":
        return False
    if exclude_rect is not None:
        left, top, right, bottom = exclude_rect
        if left <= x < right and top <= y < bottom:
            return False

    from .._win32 import ensure_dpi_aware, is_overlay_window

    ensure_dpi_aware()
    api = _desktop_user32()
    hwnd = int(api.WindowFromPoint(wintypes.POINT(int(round(x)), int(round(y)))) or 0)
    if not hwnd:
        return False
    root = int(api.GetAncestor(hwnd, _GA_ROOT) or hwnd)
    cls_hwnd = _class_name(api, hwnd)
    cls_root = _class_name(api, root) if root != hwnd else cls_hwnd
    if cls_hwnd in _DESKTOP_CLASSES or cls_root in _DESKTOP_CLASSES:
        return True

    # Allow transparent/click-through own overlays only if no opaque window beneath covers (x, y).
    if is_overlay_window(api, root, cls_root):
        return _no_opaque_app_covers_point(api, x, y)
    return False


def _no_opaque_app_covers_point(api, x: int, y: int) -> bool:
    from .._win32 import _get_dwm_attr_fn, _is_cloaked_window, is_overlay_window

    dwm_fn = _get_dwm_attr_fn()
    enum_fn = getattr(api, "EnumWindows", None)
    if _ENUM_WINDOWS_PROC is not None and isinstance(enum_fn, ctypes._CFuncPtr):
        proc_type = _ENUM_WINDOWS_PROC
    else:
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    blocked = [False]

    def _cb(hwnd, _lp):
        try:
            h = int(hwnd or 0)
            if not h or not api.IsWindowVisible(h) or api.IsIconic(h):
                return True
            cls = _class_name(api, h)
            if cls in _DESKTOP_CLASSES or is_overlay_window(api, h, cls) or _is_cloaked_window(h, dwm_fn):
                return True
            rect = wintypes.RECT()
            if api.GetWindowRect(h, ctypes.byref(rect)):
                if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                    blocked[0] = True
                    return False
        except Exception:
            return True
        return True

    cb = proc_type(_cb)
    api.EnumWindows(cb, 0)
    return not blocked[0]


def _normalize_icon_label(text: str) -> str:
    cleaned = _EXT_RE.sub("", unicodedata.normalize("NFKC", text or "").strip())
    return "".join(
        ch.lower() for ch in cleaned
        if not ch.isspace() and ch not in "·•.,!?;:()[]{}《》「」『』\"'。！？，；：（）【】-_"
    )


def _expand_alias_queries(queries: Sequence[str]) -> list[tuple[str, bool]]:
    """Return [(query_text, is_alias), ...] preserving caller order."""
    out: list[tuple[str, bool]] = []
    seen: set[str] = set()

    def push(term: str, is_alias: bool) -> None:
        key = _normalize_icon_label(term)
        if key and key not in seen:
            seen.add(key)
            out.append((term, is_alias))

    for q in queries:
        push(q, False)
    try:
        from .. import app_index

        # Avoid blocking the fast UIA path with a cold Start Menu disk walk:
        # use the full resolver when already warm (or monkeypatched in tests),
        # otherwise kick off async warm-up and read only the small alias JSON.
        idx = app_index.get_app_index()
        warm_or_patched = (
            app_index.resolve_app_target.__module__ != app_index.__name__
            or getattr(idx, "_shortcuts", None) is not None
        )
        if warm_or_patched:
            for q in queries:
                hit = app_index.resolve_app_target(q)
                if hit:
                    push(hit.canonical_name, True)
                    for cand in hit.ocr_candidates:
                        push(cand, True)
        else:
            idx.refresh_async()
            aliases = idx._load()
            norm_queries = {_normalize_icon_label(q) for q in queries}
            for canonical, terms in aliases.items():
                if any(_normalize_icon_label(t) in norm_queries for t in (canonical, *terms)):
                    push(canonical, True)
                    for term in terms:
                        push(term, True)
    except Exception:
        pass
    return out


def _score_direct_name(query: str, icon_name: str, *, is_alias: bool = False) -> tuple[float, str] | None:
    from .ocr_win import SINGLE_CHAR_WHITELIST

    q = _normalize_icon_label(query)
    n = _normalize_icon_label(icon_name)
    if not q or not n:
        return None
    if len(q) == 1 and q not in SINGLE_CHAR_WHITELIST:
        return None
    if n == q:
        return (0.98, "alias_exact") if is_alias else (1.0, "exact")
    if len(q) == 1:
        return None
    if q in n:
        penalty = 0.015 * (len(n) - len(q))
        base = 0.94 if n.startswith(q) else 0.91
        return max(0.84, base - penalty), ("alias_substring" if is_alias else "substring")
    return None


def _score_fuzzy_name(query: str, icon_name: str) -> tuple[float, str] | None:
    from .ocr_win import _pinyin_keys

    q = _normalize_icon_label(query)
    n = _normalize_icon_label(icon_name)
    if not q or not n or len(q) == 1:
        return None
    if re.search(r"[\u3400-\u9fff]", q) and re.search(r"[\u3400-\u9fff]", n):
        if abs(len(n) - len(q)) <= 2:
            q_py, q_fz = _pinyin_keys(q)
            if q_py:
                n_py, n_fz = _pinyin_keys(n)
                if n_py == q_py:
                    return 0.92, "pinyin_exact"
                if n_fz == q_fz:
                    return 0.87, "pinyin_fuzzy"
                ratio = difflib.SequenceMatcher(None, q_py, n_py).ratio()
                if ratio >= 0.84:
                    return ratio * 0.89, "pinyin_fuzzy"
    if len(q) >= 4 and abs(len(n) - len(q)) <= max(3, len(q) // 2):
        ratio = difflib.SequenceMatcher(None, q, n).ratio()
        if ratio >= 0.80:
            return min(0.86, ratio), "fuzzy"
    return None


def _pick_best_icon(
    candidates: Sequence[DesktopIcon],
    queries: Sequence[tuple[str, bool]],
    *,
    scorer: Callable[[str, str, bool], tuple[float, str] | None],
    min_score: float,
) -> tuple[DesktopIcon | None, str, float, str, bool]:
    best_score = -1.0
    best_icon: DesktopIcon | None = None
    best_query = ""
    best_kind = ""
    tied = False
    for icon in candidates:
        icon_best: tuple[float, str, str] | None = None
        for q, is_alias in queries:
            scored = scorer(q, icon.name, is_alias)
            if scored and scored[0] >= min_score:
                score = round(scored[0], 3)
                if icon_best is None or score > icon_best[0]:
                    icon_best = (score, scored[1], q)
        if icon_best is None:
            continue
        score, kind, q = icon_best
        if score > best_score:
            best_score, best_icon, best_kind, best_query, tied = score, icon, kind, q, False
        elif score == best_score and best_icon is not None and icon.center != best_icon.center:
            tied = True
    return best_icon, best_query, best_score, best_kind, tied


def match_desktop_icons(
    queries: str | Sequence[str],
    icons: Sequence[DesktopIcon],
    *,
    exclude_rect: tuple[float, float, float, float] | None = None,
    display: Any = None,
    point_visible: Callable[[int, int], bool] | None = None,
    min_score: float = 0.78,
    expand_aliases: bool = True,
) -> DesktopIconMatch | None:
    """Match desktop icons against queries and verify physical visibility at center."""
    query_list = [queries] if isinstance(queries, str) else list(queries)
    direct = [(q, False) for q in query_list if _normalize_icon_label(q)]
    if not direct or not icons:
        return None

    visible_icons: list[DesktopIcon] = []
    for icon in icons:
        if icon.offscreen:
            continue
        x1, y1, x2, y2 = icon.bbox
        if x2 <= x1 or y2 <= y1:
            continue
        if display is not None:
            cx, cy = icon.center
            dx1, dy1 = float(display.x), float(display.y)
            dx2, dy2 = dx1 + float(display.width_pt), dy1 + float(display.height_pt)
            if not (dx1 <= cx < dx2 and dy1 <= cy < dy2):
                continue
        visible_icons.append(icon)
    if not visible_icons:
        return None

    # Stage 1: zero-overhead direct exact/substring match (avoids Start Menu scan / pypinyin import).
    best_icon, best_query, best_score, best_kind, tied = _pick_best_icon(
        visible_icons, direct,
        scorer=lambda q, n, a: _score_direct_name(q, n, is_alias=a),
        min_score=min_score,
    )
    if best_icon is None and not tied:
        # Stage 2: alias expansion + pinyin/fuzzy fallback only on Stage 1 miss.
        expanded = _expand_alias_queries(query_list) if expand_aliases else direct
        best_icon, best_query, best_score, best_kind, tied = _pick_best_icon(
            visible_icons, expanded,
            scorer=lambda q, n, a: _score_direct_name(q, n, is_alias=a) or _score_fuzzy_name(q, n),
            min_score=min_score,
        )

    if best_icon is None or tied:
        return None

    cx, cy = best_icon.center
    if exclude_rect is not None:
        left, top, right, bottom = exclude_rect
        if left <= cx < right and top <= cy < bottom:
            return None
    checker = point_visible if point_visible is not None else (
        lambda px, py: is_desktop_point_visible(px, py, exclude_rect=exclude_rect)
    )
    if not checker(cx, cy):
        return None
    return DesktopIconMatch(best_query, best_icon.name, best_icon.bbox, best_score, best_kind)


def find_desktop_icon(
    queries: str | Sequence[str],
    *,
    exclude_rect: tuple[float, float, float, float] | None = None,
    display: Any = None,
    icon_provider: Callable[[], Sequence[DesktopIcon]] | None = None,
    point_visible: Callable[[int, int], bool] | None = None,
    expand_aliases: bool = True,
    use_cache: bool = True,
) -> DesktopIconMatch | None:
    """Find a visible, unoccluded desktop icon via native UIA. Never raises to callers."""
    if sys.platform != "win32" and icon_provider is None:
        return None
    if os.getenv("FREEFALL_DISABLE_DESKTOP_UIA") == "1":
        return None
    started = time.perf_counter()
    try:
        icons = icon_provider() if icon_provider is not None else list_desktop_icons(use_cache=use_cache)
        hit = match_desktop_icons(
            queries, icons, exclude_rect=exclude_rect, display=display,
            point_visible=point_visible, expand_aliases=expand_aliases,
        )
    except Exception as exc:
        _LOG.warning("Desktop UIA lookup unavailable/failed (%s), falling back to OCR", exc)
        return None
    if hit is None:
        return None
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    return DesktopIconMatch(hit.query, hit.name, hit.bbox, hit.score, hit.match_type, elapsed_ms)
