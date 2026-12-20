"""Click-through Windows guidance. Coordinates are physical desktop pixels."""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
GUIDE_OVERLAY_EXSTYLE = (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
                         | WS_EX_TOPMOST | WS_EX_TOOLWINDOW)
WDA_EXCLUDEFROMCAPTURE = 0x00000011
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
Rect = tuple[int, int, int, int]


@dataclass(frozen=True)
class GuideAnnotation:
    bbox: Rect
    hint: str
    duration_s: float = 4.0
    color: str = "#f2c66d"
    action: str = "click"


@dataclass(frozen=True)
class OverlayGeometry:
    win_x: int
    win_y: int
    win_w: int
    win_h: int
    box_rect: Rect
    label_rect: Rect
    border_px: int
    font_px: int
    label_above: bool


def compute_overlay_geometry(bbox, *, display_rect=None, dpi_scale=1.0, pad_px=8,
                             label_height_px=34, min_label_w=160) -> OverlayGeometry:
    x, y, r, b = bbox
    if r <= x or b <= y or dpi_scale <= 0:
        raise ValueError("invalid guide bounds or scale")
    pad = round(pad_px * dpi_scale)
    w = max(r - x, round(min_label_w * dpi_scale))
    h = round(label_height_px * dpi_scale)
    left, top, right, bottom = display_rect or (x-w-pad, y-h-pad*2, r+w+pad, b+h+pad*2)
    if display_rect is not None and (r <= left or x >= right or b <= top or y >= bottom):
        raise ValueError("guide bounds outside display")
    w, h = min(w, right-left), min(h, bottom-top)
    above = y - pad - h >= top
    lx = max(left, min((x+r-w)//2, right-w))
    ly = max(top, min(y-pad-h if above else b+pad, bottom-h))
    wx, wy = max(left, min(x-pad, lx)), max(top, min(y-pad, ly))
    wr, wb = min(right, max(r+pad, lx+w)), min(bottom, max(b+pad, ly+h))
    if wr <= wx or wb <= wy:
        raise ValueError("guide bounds outside display")
    return OverlayGeometry(wx, wy, wr-wx, wb-wy, (x-wx, y-wy, r-wx, b-wy),
                           (lx-wx, ly-wy, lx+w-wx, ly+h-wy),
                           max(3, round(3*dpi_scale)), max(10, round(11*dpi_scale)), above)


_handles: set[int] = set()
_lock = threading.Lock()


def register_overlay_hwnd(hwnd: int):
    if hwnd:
        with _lock:
            _handles.add(int(hwnd))


def unregister_overlay_hwnd(hwnd: int):
    with _lock:
        _handles.discard(int(hwnd))


def is_guide_overlay_hwnd(hwnd: int) -> bool:
    with _lock:
        return hwnd in _handles


def _configure_user32(api) -> None:
    """Set explicit 64-bit Win32 prototypes on real ctypes functions; leave test mocks untouched."""
    specs = (
        ("GetWindowLongW", [wintypes.HWND, ctypes.c_int], wintypes.LONG),
        ("SetWindowLongW", [wintypes.HWND, ctypes.c_int, wintypes.LONG], wintypes.LONG),
        ("SetWindowPos", [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
        ("SetWindowDisplayAffinity", [wintypes.HWND, wintypes.DWORD], wintypes.BOOL),
        ("ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
        ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
        ("GetMonitorInfoW", [wintypes.HANDLE, ctypes.c_void_p], wintypes.BOOL),
    )
    for name, argtypes, restype in specs:
        fn = getattr(api, name, None)
        if isinstance(fn, ctypes._CFuncPtr):
            fn.argtypes = argtypes
            fn.restype = restype


def apply_overlay_window_styles(hwnd: int, *, user32=None) -> int:
    api = user32 or ctypes.windll.user32
    _configure_user32(api)
    style = api.GetWindowLongW(hwnd, GWL_EXSTYLE) | GUIDE_OVERLAY_EXSTYLE
    api.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    api.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    try:
        api.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass
    register_overlay_hwnd(hwnd)
    return style


def _monitor(x, y):
    fn = ctypes.windll.user32.MonitorFromPoint
    if isinstance(fn, ctypes._CFuncPtr):
        fn.argtypes = [wintypes.POINT, wintypes.DWORD]
        fn.restype = wintypes.HANDLE
    return fn(wintypes.POINT(x, y), 2)


def get_dpi_scale_for_point(x: int, y: int) -> float:
    if sys.platform == "win32":
        try:
            dx, dy = wintypes.UINT(), wintypes.UINT()
            fn = ctypes.windll.shcore.GetDpiForMonitor
            if isinstance(fn, ctypes._CFuncPtr):
                fn.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
                fn.restype = ctypes.c_long
            if not fn(wintypes.HANDLE(_monitor(x, y)), 0, ctypes.byref(dx), ctypes.byref(dy)) and dx.value:
                return dx.value / 96.0
        except (AttributeError, OSError, ctypes.ArgumentError):
            pass
    return 1.0


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("rect", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


class _TkBackend:
    def __init__(self, root):
        import tkinter as tk
        from ._win32 import ensure_dpi_aware

        ensure_dpi_aware()
        self.api = ctypes.windll.user32
        _configure_user32(self.api)
        self.win = win = tk.Toplevel(root)
        # Keep the unstyled 1x1 window off-screen while Tk creates its native HWND.
        win.geometry("1x1+-32000+-32000")
        win.attributes("-disabled", True)
        win.overrideredirect(True)
        key = "#010203"
        win.configure(bg=key)
        win.attributes("-topmost", True, "-transparentcolor", key)
        self.canvas = tk.Canvas(win, bg=key, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        win.update_idletasks()
        self.hwnd = self.api.GetAncestor(win.winfo_id(), 2)
        if not self.hwnd:
            win.destroy()
            raise OSError("missing guide HWND")
        self.hide()
        apply_overlay_window_styles(self.hwnd, user32=self.api)

    def display_rect(self, x, y):
        info = _MonitorInfo(ctypes.sizeof(_MonitorInfo))
        if self.api.GetMonitorInfoW(wintypes.HANDLE(_monitor(x, y)), ctypes.byref(info)):
            r = info.rect
            return r.left, r.top, r.right, r.bottom

    def show(self, ann, g):
        c = self.canvas
        c.delete("all")
        self.win.geometry(f"{g.win_w}x{g.win_h}")
        c.configure(width=g.win_w, height=g.win_h)
        x, y, r, b = g.box_rect
        p = g.border_px
        for rect in ((x, y, r, y+p), (x, b-p, r, b), (x, y, x+p, b), (r-p, y, r, b)):
            c.create_rectangle(*rect, fill=ann.color, outline="")
        x, y, r, b = g.label_rect
        radius = (b-y)//2
        c.create_line(x+radius, y+radius, r-radius, y+radius, width=b-y,
                      capstyle="round", fill=ann.color)
        c.create_text((x+r)//2, (y+b)//2, text=ann.hint, fill="#151821",
                      font=("Microsoft YaHei UI", -g.font_px, "bold"))
        self.win.update_idletasks()
        if not self.api.SetWindowPos(self.hwnd, HWND_TOPMOST, g.win_x, g.win_y, g.win_w, g.win_h,
                                     SWP_NOACTIVATE | SWP_SHOWWINDOW):
            raise ctypes.WinError()

    def hide(self):
        self.api.ShowWindow(self.hwnd, SW_HIDE)

    def destroy(self):
        self.win.destroy()


class GuideOverlay:
    def __init__(self, root=None, *, backend=None, default_duration_s: float = 4.0, timer_factory=None):
        self.root = root
        self.backend = backend
        if backend is None and root is not None and sys.platform == "win32":
            self.backend = _TkBackend(root)
        self.default_duration_s = default_duration_s
        self.timer_factory = timer_factory
        self.hwnd = int(getattr(self.backend, "hwnd", 0) or 0)
        register_overlay_hwnd(self.hwnd)
        self.visible = False
        self.current: GuideAnnotation | None = None
        self._cancel = None
        self._generation = 0
        self._destroyed = False

    def show(self, annotation: GuideAnnotation) -> OverlayGeometry:
        if self._destroyed:
            raise RuntimeError("guide overlay destroyed")
        self.clear()
        duration = annotation.duration_s if annotation.duration_s is not None else self.default_duration_s
        if not 0 < duration < float("inf"):
            raise ValueError("invalid guide duration")
        l, t, r, b = annotation.bbox
        x, y = (l+r)//2, (t+b)//2
        bounds = getattr(self.backend, "display_rect", None)
        g = compute_overlay_geometry(annotation.bbox, dpi_scale=get_dpi_scale_for_point(x, y),
                                     display_rect=bounds(x, y) if callable(bounds) else bounds,
                                     min_label_w=max(160, 14*len(annotation.hint)+32))
        if self.backend is not None:
            self.backend.show(annotation, g)
        self.current = annotation
        self.visible = True
        generation = self._generation

        def expire():
            if generation == self._generation:
                self.clear()

        if self.root is not None and self.timer_factory is None:
            token = self.root.after(max(1, round(duration*1000)), expire)
            self._cancel = lambda: self.root.after_cancel(token)
        else:
            timer = (self.timer_factory or threading.Timer)(duration, expire)
            self._cancel = timer.cancel
            if not self.timer_factory:
                timer.daemon = True
            if hasattr(timer, "start"):
                timer.start()
        return g

    def clear(self) -> None:
        self._generation += 1
        cancel, self._cancel = self._cancel, None
        if cancel:
            try:
                cancel()
            except Exception:
                pass
        if self.visible and self.backend is not None:
            self.backend.hide()
        self.visible = False
        self.current = None

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self.clear()
        unregister_overlay_hwnd(self.hwnd)
        self.hwnd = 0
        if self.backend is not None:
            self.backend.destroy()
