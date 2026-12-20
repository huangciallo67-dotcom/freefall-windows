"""Small Win32 helpers shared by the Windows-only backends.

ctypes only: no new dependency, and nothing here is imported on other platforms
except for the shared tag constant (which is plain data).
"""
from __future__ import annotations

import ctypes
import os
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from ctypes import wintypes
from typing import Any

# Marks our own injected events in dwExtraInfo so the input hook can tell
# agent input from real user input, like Quartz's kCGEventSourceUserData tag.
OUR_TAG = 0x05C7D1FE

_DPI_AWARE = False

_GA_ROOT = 2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20
_ERROR_ACCESS_DENIED = 5


def is_process_elevated() -> bool:
    """Return True if the current Windows process is running with Administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def inspect_window_at(x: float, y: float) -> dict[str, Any]:
    """Inspect the top-level window under physical screen point (x, y) and check for UIPI mismatch.

    When Freefall runs as a standard user and the target window (e.g. a PC game launcher
    like Hypergryph/Arknights or an admin tool) runs elevated, Windows UIPI silently drops
    SendInput mouse/keyboard events even though SendInput reports success.
    """
    info: dict[str, Any] = {
        "hwnd": 0,
        "pid": 0,
        "title": "",
        "target_elevated": False,
        "self_elevated": is_process_elevated(),
        "uipi_blocked": False,
    }
    if sys.platform != "win32":
        return info

    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    pt = wintypes.POINT(int(round(x)), int(round(y)))
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return info
    root = user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
    info["hwnd"] = int(root)
    if is_overlay_window(user32, root):
        info["overlay"] = True

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    info["pid"] = int(pid.value)
    if pid.value == os.getpid():
        info["self_window"] = True
        info["overlay"] = True

    length = user32.GetWindowTextLengthW(root)
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(root, buf, length + 1)
        info["title"] = buf.value.strip()

    info["target_elevated"] = _pid_elevated(pid.value, info["self_elevated"])
    info["uipi_blocked"] = info["target_elevated"] and not info["self_elevated"]
    return info


def _check_pid_uipi_blocked(pid: int) -> bool:
    return not is_process_elevated() and _pid_elevated(pid, False)


def _pid_elevated(pid: int, self_elevated: bool) -> bool:
    if pid <= 4 or pid == os.getpid():
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    hproc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED and not self_elevated
    try:
        htok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(hproc, _TOKEN_QUERY, ctypes.byref(htok)):
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED and not self_elevated
        try:
            elev = wintypes.DWORD()
            size = wintypes.DWORD()
            if advapi32.GetTokenInformation(
                htok, _TOKEN_ELEVATION, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(size)
            ):
                return bool(elev.value)
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED and not self_elevated
        finally:
            kernel32.CloseHandle(htok)
    finally:
        kernel32.CloseHandle(hproc)


def focus_window_at(x: float, y: float) -> int:
    """Bring the top-level window at physical screen point (x, y) to the foreground."""
    if sys.platform != "win32":
        return 0
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    hwnd = user32.WindowFromPoint(wintypes.POINT(int(round(x)), int(round(y))))
    if not hwnd:
        return 0
    root = user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    if int(pid.value) == os.getpid() or is_overlay_window(user32, root):
        return 0
    if int(user32.GetForegroundWindow() or 0) != int(root):
        try:
            user32.SetForegroundWindow(root)
        except Exception:
            pass
    return int(root)


def get_active_target_window_rect() -> tuple[int, int, int, int] | None:
    target = _active_target_window()
    return target[1] if target else None


def is_overlay_window(api, hwnd, class_name=None):
    """Exclude pass-through layers and non-activating popups, not ordinary topmost apps."""
    from .guide_overlay import is_guide_overlay_hwnd
    if is_guide_overlay_hwnd(int(hwnd or 0)):
        return True
    if class_name is None:
        api.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        class_name = _class_name(api, hwnd)
    if class_name.casefold() in {"tooltips_class32", "tooltip", "sysshadow"}:
        return True
    api.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    api.GetWindowLongW.restype = wintypes.LONG
    style = api.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
    layered_transparent = 0x00080000 | 0x00000020
    return isinstance(style, int) and bool(
        style & 0x08000000 or style & layered_transparent == layered_transparent)  # WS_EX_NOACTIVATE


_INTERACTIVE_GAME_AND_APP_CLASSES = frozenset({
    "UnityWndClass", "UnrealWindow", "SDL_app", "GLFW30",
    "CabinetWClass", "ExploreWClass", "ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS",
})


def _get_dwm_attr_fn():
    """Load DwmGetWindowAttribute once per scan; returns None if unavailable or mocked."""
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        fn = getattr(dwmapi, "DwmGetWindowAttribute", None)
        if not isinstance(fn, ctypes._CFuncPtr):
            return None
        fn.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        fn.restype = ctypes.c_long
        return fn
    except Exception:
        return None


def _is_cloaked_window(hwnd: int, dwm_fn=None) -> bool:
    """True when DWM marks a window cloaked (invisible UWP/virtual-desktop shell window)."""
    if not hwnd or hwnd <= 0:
        return False
    fn = dwm_fn if dwm_fn is not None else _get_dwm_attr_fn()
    if fn is None:
        return False
    try:
        cloaked = wintypes.DWORD(0)
        rc = fn(wintypes.HWND(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))  # DWMWA_CLOAKED
        return rc == 0 and bool(cloaked.value)
    except Exception:
        return False


def _is_non_app_roi_window(
    api,
    hwnd: int,
    cls_name: str,
    my_pid: int,
    skip_classes: set[str],
    *,
    dwm_fn=None,
) -> tuple[bool, int | None, int | None]:
    """Return (exclude, ex_style_or_none, title_len_or_none) for ROI filtering.

    Excludes tool windows, transparent/cloaked widgets, disabled shells and desktop gadgets,
    while preserving fullscreen games and interactive layered app windows.
    """
    if not hwnd or cls_name in skip_classes or is_overlay_window(api, hwnd, cls_name):
        return True, None, None
    ex_style = api.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
    ex_int = ex_style if isinstance(ex_style, int) else None
    title_len_raw = api.GetWindowTextLengthW(hwnd) if callable(getattr(api, "GetWindowTextLengthW", None)) else None
    title_len = title_len_raw if isinstance(title_len_raw, int) else None
    if ex_int is not None:
        # WS_EX_TOOLWINDOW (0x80), WS_EX_TRANSPARENT (0x20), WS_EX_NOACTIVATE (0x08000000)
        if ex_int & (0x00000080 | 0x00000020 | 0x08000000):
            return True, ex_int, title_len
        if ex_int & 0x00080000:  # WS_EX_LAYERED: skip invisible/mostly transparent gadgets
            glwa = getattr(api, "GetLayeredWindowAttributes", None)
            if callable(glwa):
                cr = wintypes.COLORREF(0)
                alpha = ctypes.c_ubyte(255)
                flags = wintypes.DWORD(0)
                ok = glwa(hwnd, ctypes.byref(cr), ctypes.byref(alpha), ctypes.byref(flags))
                if isinstance(ok, int) and ok and (flags.value & 0x2) and alpha.value < 64:
                    return True, ex_int, title_len
    wnd_style = api.GetWindowLongW(hwnd, -16)  # GWL_STYLE
    if isinstance(wnd_style, int) and (wnd_style & 0x08000000):  # WS_DISABLED
        return True, ex_int, title_len
    get_win = getattr(api, "GetWindow", None)
    if callable(get_win):
        owner = get_win(hwnd, 4)  # GW_OWNER
        if isinstance(owner, int) and owner:
            owner_pid = wintypes.DWORD(0)
            api.GetWindowThreadProcessId(owner, ctypes.byref(owner_pid))
            if int(owner_pid.value) == my_pid:
                return True, ex_int, title_len
            owner_cls = ctypes.create_unicode_buffer(128)
            api.GetClassNameW(owner, owner_cls, 128)
            if owner_cls.value in skip_classes:
                return True, ex_int, title_len
    if _is_cloaked_window(hwnd, dwm_fn):
        return True, ex_int, title_len
    return False, ex_int, title_len


def _active_target_window() -> tuple[int, tuple[int, int, int, int]] | None:
    """Return the HWND and physical bounds of the same visible non-Freefall app.

    Cropping OCR to the active foreground app (e.g. Arknights launcher or game window)
    first cuts RapidOCR latency from ~2.8s down to ~0.3s while eliminating desktop-icon clutter.
    """
    if sys.platform != "win32":
        return None
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    for attr, args, res in (
        ("GetWindowTextLengthW", [wintypes.HWND], ctypes.c_int),
        ("GetWindow", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
        ("GetLayeredWindowAttributes", [
            wintypes.HWND, ctypes.POINTER(wintypes.COLORREF),
            ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(wintypes.DWORD),
        ], wintypes.BOOL),
    ):
        fn = getattr(user32, attr, None)
        if isinstance(fn, ctypes._CFuncPtr):
            fn.argtypes = args
            fn.restype = res

    dwm_fn = _get_dwm_attr_fn()
    my_pid = os.getpid()
    skip_classes = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "Windows.UI.Core.CoreWindow"}

    def _valid_rect(hwnd: int) -> tuple[int, tuple[int, int, int, int]] | None:
        if not hwnd:
            return None
        root = int(user32.GetAncestor(hwnd, _GA_ROOT) or hwnd)
        if not user32.IsWindowVisible(root) or user32.IsIconic(root):
            return None
        for handle in (hwnd, root) if root != hwnd else (root,):
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            if int(pid.value) == my_pid or int(pid.value) <= 4:
                return None
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(root, cls_buf, 128)
        cls_name = cls_buf.value
        excluded, ex_int, title_len = _is_non_app_roi_window(
            user32, root, cls_name, my_pid, skip_classes, dwm_fn=dwm_fn,
        )
        if excluded:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(root, ctypes.byref(rect)):
            return None
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 240 or h < 160:
            return None
        # Filter untitled non-fullscreen topmost widgets/toolbars without rejecting fullscreen games.
        is_topmost_non_app = ex_int is not None and bool(ex_int & 0x00000008) and not (ex_int & 0x00040000)
        if cls_name not in _INTERACTIVE_GAME_AND_APP_CLASSES:
            if is_topmost_non_app and title_len == 0 and (w < 1200 or h < 700):
                return None
            if (title_len == 0 or is_topmost_non_app) and (w < 320 or h < 200):
                return None
        return root, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    # 1. Foreground window if it isn't Freefall itself
    fg = int(user32.GetForegroundWindow() or 0)
    r = _valid_rect(fg)
    if r is not None:
        return r

    # 2. Otherwise walk top-to-bottom z-order for the first visible non-Freefall app window
    found: list[tuple[int, tuple[int, int, int, int]]] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    def _cb(hwnd, _lp):
        vr = _valid_rect(int(hwnd))
        if vr is not None:
            found.append(vr)
            return False
        return True

    cb = EnumWindowsProc(_cb)
    user32.EnumWindows(cb, 0)
    return found[0] if found else None


def relaunch_as_admin(workspace: str) -> bool:
    """Launch Freefall Windows elevated via the standard Windows UAC prompt (ShellExecuteW runas)."""
    if sys.platform != "win32":
        return False
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    frozen = getattr(sys, "frozen", False)
    if not frozen and os.path.isfile(pyw):
        exe = pyw
    clean_ws = workspace.strip().strip('"').strip("'")
    params = ("" if frozen else "-m freefall.cli win ") + f'--cwd "{clean_ws}"'
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    shell32.ShellExecuteW.restype = wintypes.HINSTANCE
    rc = shell32.ShellExecuteW(None, "runas", exe, params, clean_ws or None, 1)
    return int(rc) > 32


def ensure_dpi_aware() -> None:
    """Put the process in per-monitor DPI-aware mode (once).

    Display rects, cursor positions and mouse injection then all share the
    same physical virtual-screen pixel space instead of being virtualized by
    Windows at non-100% scaling.
    """
    global _DPI_AWARE
    if _DPI_AWARE or sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # Windows 10 1703+ supports per-monitor awareness v2.
    set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
    if set_context and set_context(ctypes.c_void_p(-4)):
        _DPI_AWARE = True
        return

    # Earlier builds support v1. If the host already set a DPI mode, Windows
    # rejects changes. Verify that the current mode still gives physical pixels.
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
    per_monitor = 2
    if shcore.SetProcessDpiAwareness(per_monitor) != 0:
        current = ctypes.c_int()
        if shcore.GetProcessDpiAwareness(None, ctypes.byref(current)) != 0 or current.value != per_monitor:
            raise RuntimeError("Per-monitor DPI awareness unavailable. Run Freefall in a fresh Python process.")
    _DPI_AWARE = True


_GA_PARENT = 1
PROTECTED_SHELL_CLASSES: frozenset[str] = frozenset({
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
})
_EXPLORER_BARS = {
    "ToolbarWindow32", "ReBarWindow32", "Breadcrumb Parent", "Address Band Root",
    "SearchEditBoxWrapperClass", "TravelBand", "Edit", "ComboBox", "UIRibbonCommandBarDock",
    "UIRibbonWorkPane", "NetUIHWND", "Microsoft.UI.Content.DesktopChildSiteBridge",
    "InputSiteWindowClass", "msctls_statusbar32",
}


@dataclass(frozen=True)
class ClickDecision:
    click_count: int
    reason: str
    hwnd: int = 0
    root_hwnd: int = 0
    class_name: str = ""
    root_class_name: str = ""
    class_chain: tuple[str, ...] = ()


@dataclass(frozen=True)
class ForegroundWindowInfo:
    hwnd: int
    root_hwnd: int
    class_name: str
    root_class_name: str
    pid: int
    title: str
    uipi_blocked: bool
    blocked_reason: str | None

    @property
    def safe(self) -> bool:
        return self.blocked_reason is None


@dataclass(frozen=True)
class WindowActionResult:
    ok: bool
    action: str
    blocked: bool
    uipi_blocked: bool
    hwnd: int
    class_name: str
    message: str


def _window_api():
    api = ctypes.WinDLL("user32", use_last_error=True)
    for func, args in (
        (api.GetAncestor, [wintypes.HWND, wintypes.UINT]),
        (api.WindowFromPoint, [wintypes.POINT]),
        (api.GetForegroundWindow, []),
    ):
        func.argtypes = args
        func.restype = wintypes.HWND
    api.GetClassNameW.argtypes = api.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    api.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    api.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    return api


def _class_name(api, hwnd):
    buf = ctypes.create_unicode_buffer(256)
    api.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def get_double_click_interval_ms() -> int:
    try:
        ms = ctypes.windll.user32.GetDoubleClickTime() or 500
    except Exception:
        ms = 500
    if ms < 150:
        return max(25, min(60, int(ms * 0.4)))
    return max(40, min(60, int(ms * 0.12)))


def decide_click_count_at(x: int, y: int, *, requested_count: int = 1, smart_double: bool = False) -> ClickDecision:
    if requested_count >= 2:
        return ClickDecision(2, "explicit_double")
    if not smart_double:
        return ClickDecision(1, "explicit_single")
    if sys.platform != "win32":
        return ClickDecision(1, "no_window")
    ensure_dpi_aware()
    api = _window_api()
    hwnd = api.WindowFromPoint(wintypes.POINT(round(x), round(y)))
    if not hwnd:
        return ClickDecision(1, "no_window")
    root = api.GetAncestor(hwnd, _GA_ROOT) or hwnd
    root_name = _class_name(api, root)
    chain = {}
    cur = hwnd
    while cur and cur not in chain and len(chain) < 16:
        chain[cur] = _class_name(api, cur)
        if cur == root:
            break
        cur = api.GetAncestor(cur, _GA_PARENT)
    name = chain[hwnd]
    classes = set(chain.values())

    def decision(count, reason):
        return ClickDecision(count, reason, hwnd, root, name, root_name, tuple(chain.values()))

    if root_name in {"Progman", "WorkerW"} and classes & {"SysListView32", "SHELLDLL_DefView"}:
        return decision(2, "desktop_icon")
    if root_name in {"CabinetWClass", "ExploreWClass"}:
        if classes & {"SysTreeView32", "NamespaceTreeControl"}:
            return decision(1, "explorer_nav_tree")
        if classes & _EXPLORER_BARS:
            return decision(1, "explorer_top_bar")
        rect = wintypes.RECT()
        if api.GetWindowRect(root, ctypes.byref(rect)) and rect.bottom > rect.top and rect.right > rect.left:
            try:
                api.GetDpiForWindow.argtypes = [wintypes.HWND]
                dpi = api.GetDpiForWindow(root) or 96
            except Exception:
                dpi = 96
            if y < rect.top + int(110 * (dpi / 96.0)):
                return decision(1, "explorer_top_bar")
        if name in {"DirectUIHWND", "SysListView32"}:
            return decision(2, "explorer_list")
    return decision(1, "default_single")


def root_window(hwnd):
    """Resolve a possibly stale child handle again before using a captured frame."""
    if not hwnd or sys.platform != "win32":
        return hwnd
    return _window_api().GetAncestor(hwnd, _GA_ROOT) or hwnd


def inspect_foreground_window() -> ForegroundWindowInfo:
    api = _window_api() if sys.platform == "win32" else None
    return _inspect_window(api, api.GetForegroundWindow() if api else 0)


def inspect_ocr_target() -> tuple[ForegroundWindowInfo, tuple[int, int, int, int]] | None:
    """When our HUD owns focus, identify the app whose pixels supply the OCR crop."""
    target = _active_target_window()
    if not target:
        return None
    hwnd, rect = target
    return _inspect_window(_window_api(), hwnd), rect


def _inspect_window(api, hwnd) -> ForegroundWindowInfo:
    if not hwnd:
        return ForegroundWindowInfo(0, 0, "", "", 0, "", False, "no_foreground_window")
    root = api.GetAncestor(hwnd, _GA_ROOT) or hwnd
    name, root_name = _class_name(api, hwnd), _class_name(api, root)

    def pid_for(handle):
        pid = wintypes.DWORD()
        api.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        return pid.value

    pid = pid_for(root)
    child = pid_for(hwnd) if hwnd != root else pid
    reason = None
    if {name, root_name} & PROTECTED_SHELL_CLASSES:
        reason = "protected_shell"
    elif os.getpid() in (pid, child):
        reason = "self_process"
    elif not (name and root_name and pid and child):
        reason = "no_foreground_window"
    blocked = reason is None and any(_check_pid_uipi_blocked(p) for p in {pid, child})
    if reason is None and is_overlay_window(api, root, root_name):
        reason = "overlay"
    title = ctypes.create_unicode_buffer(1024)
    api.GetWindowTextW(root, title, len(title))
    return ForegroundWindowInfo(hwnd, root, name, root_name, pid, title.value, blocked, reason)


def get_blind_click_point() -> tuple[int, int]:
    """Physical client centre, falling back only for an unusable foreground."""
    from .capture.displays import pick_display

    ensure_dpi_aware()
    info = inspect_foreground_window()
    # OUR_TAG tags injected events. inspect_foreground_window identifies our HWND by PID.
    if info.hwnd and info.safe and not ({info.class_name, info.root_class_name} & PROTECTED_SHELL_CLASSES):
        api = _window_api()
        api.IsIconic.argtypes = [wintypes.HWND]
        api.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        api.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        rect = wintypes.RECT()
        if not api.IsIconic(info.hwnd) and api.GetClientRect(info.hwnd, ctypes.byref(rect)):
            if rect.right > rect.left and rect.bottom > rect.top:
                point = wintypes.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                if api.ClientToScreen(info.hwnd, ctypes.byref(point)):
                    return point.x, point.y
    main = pick_display(1)
    return int(main.x + main.width_pt // 2), int(main.y + main.height_pt // 2)


def send_window_hotkey(keys: list[str]) -> None:
    from .act.events import OSEvent
    from .act.windows import WindowsBackend

    backend = WindowsBackend()
    with ExitStack() as releases:
        for key in keys:
            key = {"ctrl": "control", "alt": "option"}.get(key, key)
            backend.post(OSEvent(kind="key_down", key=key))
            releases.callback(backend.post, OSEvent(kind="key_up", key=key))


def execute_window_action(action: str, *, send_hotkey=None) -> WindowActionResult:
    info = inspect_foreground_window()

    def result(ok, message, *, blocked=False, uipi=False):
        return WindowActionResult(ok, action, blocked, uipi, info.hwnd, info.class_name, message)

    if not info.safe:
        reason = {"protected_shell": "桌面或任务栏受保护", "self_process": "不能操作 Freefall 自身窗口",
                  "no_foreground_window": "没有可操作的前台窗口"}
        return result(False, reason.get(info.blocked_reason, "窗口受保护"), blocked=True)
    admin = "Windows 权限隔离（UIPI）阻止窗口操作，请使用管理员重启 Freefall。"
    if info.uipi_blocked:
        return result(False, admin, uipi=True)
    try:
        if action in {"minimize", "maximize"}:
            api = _window_api()
            ctypes.set_last_error(0)
            api.ShowWindow(info.root_hwnd or info.hwnd, 6 if action == "minimize" else 3)
            if ctypes.get_last_error() == _ERROR_ACCESS_DENIED:
                return result(False, admin, uipi=True)
        elif action in {"close_window", "close_tab"}:
            (send_hotkey or send_window_hotkey)(["alt", "f4"] if action == "close_window" else ["ctrl", "w"])
        else:
            return result(False, f"未知窗口操作 {action}")
    except Exception as exc:
        return result(False, f"窗口操作失败 {exc}")
    return result(True, f"已执行 {action} {info.title}")
