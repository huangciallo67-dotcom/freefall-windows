"""Small Win32 helpers shared by the Windows-only backends.

ctypes only: no new dependency, and nothing here is imported on other platforms
except for the shared tag constant (which is plain data).
"""
from __future__ import annotations

import ctypes
import os
import sys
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
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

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

    pt = wintypes.POINT(int(round(x)), int(round(y)))
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return info
    root = user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
    info["hwnd"] = int(root)

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    info["pid"] = int(pid.value)

    length = user32.GetWindowTextLengthW(root)
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(root, buf, length + 1)
        info["title"] = buf.value.strip()

    if pid.value <= 4 or pid.value == os.getpid():
        return info

    hproc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not hproc:
        err = ctypes.get_last_error()
        if err == _ERROR_ACCESS_DENIED and not info["self_elevated"]:
            info["target_elevated"] = True
            info["uipi_blocked"] = True
        return info

    try:
        htok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(hproc, _TOKEN_QUERY, ctypes.byref(htok)):
            err = ctypes.get_last_error()
            if err == _ERROR_ACCESS_DENIED and not info["self_elevated"]:
                info["target_elevated"] = True
                info["uipi_blocked"] = True
            return info
        try:
            elev = wintypes.DWORD(0)
            ret_len = wintypes.DWORD(0)
            if advapi32.GetTokenInformation(
                htok, _TOKEN_ELEVATION, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
            ):
                info["target_elevated"] = bool(elev.value)
                if info["target_elevated"] and not info["self_elevated"]:
                    info["uipi_blocked"] = True
        finally:
            kernel32.CloseHandle(htok)
    finally:
        kernel32.CloseHandle(hproc)
    return info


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
    if int(pid.value) == os.getpid():
        return 0
    if int(user32.GetForegroundWindow() or 0) != int(root):
        try:
            user32.SetForegroundWindow(root)
        except Exception:
            pass
    return int(root)


def get_active_target_window_rect() -> tuple[int, int, int, int] | None:
    """Return physical (left, top, right, bottom) of the topmost visible non-Freefall app window.

    Cropping OCR to the active foreground app (e.g. Arknights launcher or game window)
    first cuts RapidOCR latency from ~2.8s down to ~0.3s while eliminating desktop-icon clutter.
    """
    if sys.platform != "win32":
        return None
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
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

    my_pid = os.getpid()
    skip_classes = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "Windows.UI.Core.CoreWindow"}

    def _valid_rect(hwnd: int) -> tuple[int, int, int, int] | None:
        if not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) == my_pid or int(pid.value) <= 4:
            return None
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        if cls_buf.value in skip_classes:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 240 or h < 160:
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

    # 1. Foreground window if it isn't Freefall itself
    fg = int(user32.GetForegroundWindow() or 0)
    r = _valid_rect(fg)
    if r is not None:
        return r

    # 2. Otherwise walk top-to-bottom z-order for the first visible non-Freefall app window
    found: list[tuple[int, int, int, int]] = []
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
    if os.path.isfile(pyw):
        exe = pyw
    clean_ws = workspace.strip().strip('"').strip("'")
    params = f'-m freefall.cli win --cwd "{clean_ws}"'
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
