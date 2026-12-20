"""One-shot free-threaded Windows Graphics Capture sessions."""
from __future__ import annotations

import atexit
import ctypes as ct
import logging
import os
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from ctypes import wintypes as wt
from typing import Any, Callable

from PIL import Image

from ..types import DisplayGeometry
from .backends import CaptureError, MSSBackend
from .gate import downscale
from .winrt_ocr_native import _await_operation

_LOG = logging.getLogger(__name__)


class WGCHandleTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0

    def acquire(self) -> None:
        with self._lock:
            self._count += 1

    def release(self) -> None:
        with self._lock:
            self._count -= 1

    @property
    def active_count(self) -> int:
        with self._lock:
            return self._count

    def snapshot(self) -> dict[str, int]:
        return {"active_handles": self.active_count}


_TRACKER = WGCHandleTracker()


def _close(handle: Any) -> None:
    with suppress(Exception):
        close = getattr(handle, "close", None) or getattr(handle, "Release", None)
        if close:
            close()


class WGCFrame:
    def __init__(self, software_bitmap: Any = None, width: int = 0, height: int = 0,
                 source: str = "wgc", *, image: Image.Image | None = None,
                 handles: list[Any] | None = None, on_close: Callable[[], None] | None = None):
        self._lock = threading.Lock()
        self._closed = False
        self._in_use = 0
        self._pending_close = False
        self._handles = list(handles or ())
        self._on_close = on_close
        self._attached: list[Image.Image] = []
        self._image = image
        self.software_bitmap = software_bitmap
        self.source = source
        self.width, self.height = image.size if image is not None else (width, height)
        if software_bitmap is not None and all(h is not software_bitmap for h in self._handles):
            self._handles.append(software_bitmap)

    @property
    def size(self) -> tuple[int, int]:
        return self.width, self.height

    def to_pil(self) -> Image.Image:
        if self._image is None:
            with self.borrow_bitmap() as bitmap:
                if bitmap is None:
                    raise RuntimeError("WGC bitmap unavailable")
                from winrt.windows.storage.streams import Buffer

                buf = Buffer(self.width * self.height * 4)
                try:
                    bitmap.copy_to_buffer(buf)
                    try:
                        raw = bytes(buf)
                    except TypeError:
                        from winrt.windows.security.cryptography import CryptographicBuffer

                        raw = bytes(CryptographicBuffer.copy_to_byte_array(buf))
                finally:
                    _close(buf)
                self._image = Image.frombytes("RGB", self.size, raw, "raw", "BGRX")
        return self._image

    image = property(to_pil)

    def attach_to_image(self, img: Image.Image) -> Image.Image:
        with self._lock:
            if self._closed or img.size != self.size:
                raise RuntimeError("Expected a live, native-size frame")
            setattr(img, "_wgc_bitmap", self.software_bitmap)
            setattr(img, "_wgc_frame", self)
            self._attached.append(img)
            return img

    @contextmanager
    def borrow_bitmap(self):
        """Pin the native SoftwareBitmap while in-flight OCR reads it."""
        with self._lock:
            if self._closed or self.software_bitmap is None:
                yield None
                return
            self._in_use += 1
            bitmap = self.software_bitmap
        try:
            yield bitmap
        finally:
            release_handles: list[Any] = []
            on_close = None
            with self._lock:
                self._in_use -= 1
                if self._in_use == 0 and self._pending_close:
                    self._pending_close = False
                    self.software_bitmap = None
                    release_handles = list(reversed(self._handles))
                    self._handles.clear()
                    on_close, self._on_close = self._on_close, None
            for handle in release_handles:
                _close(handle)
            if on_close:
                on_close()

    def close(self) -> None:
        release_handles: list[Any] = []
        on_close = None
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for img in self._attached:
                if getattr(img, "_wgc_bitmap", None) is self.software_bitmap:
                    setattr(img, "_wgc_bitmap", None)
                if getattr(img, "_wgc_frame", None) is self:
                    setattr(img, "_wgc_frame", None)
            self._attached.clear()
            if self._in_use > 0:
                self._pending_close = True
                return
            self.software_bitmap = None
            release_handles = list(reversed(self._handles))
            self._handles.clear()
            on_close, self._on_close = self._on_close, None
        for handle in release_handles:
            _close(handle)
        if on_close:
            on_close()

    def __enter__(self) -> WGCFrame:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()


def is_wgc_supported() -> bool:
    if sys.platform != "win32" or os.getenv("FREEFALL_DISABLE_WGC") == "1":
        return False
    try:
        from winrt.windows.graphics.capture import GraphicsCaptureSession
        return bool(GraphicsCaptureSession.is_supported())
    except Exception:
        return False


def wgc_capture_status() -> dict[str, Any]:
    supported = is_wgc_supported()
    forced = os.getenv("FREEFALL_CAPTURE_BACKEND", "").lower() == "mss"
    return dict(supported=supported, backend="wgc" if supported and not forced else "mss",
                reason="MSS selected" if forced else "supported" if supported else
                "WGC unavailable or disabled")


@contextmanager
def _com_mta_scope():
    if sys.platform != "win32":
        yield
        return
    ole = ct.windll.ole32
    func_ptr = getattr(ct, "_CFuncPtr", None)
    if func_ptr is not None and isinstance(getattr(ole, "CoInitializeEx", None), func_ptr):
        ole.CoInitializeEx.argtypes = [ct.c_void_p, wt.DWORD]
        ole.CoInitializeEx.restype = ct.c_long
        ole.CoUninitialize.argtypes = []
        ole.CoUninitialize.restype = None
    # Accept S_OK (0), S_FALSE (1), or RPC_E_CHANGED_MODE (0x80010106, reuse existing STA).
    hr_u32 = ole.CoInitializeEx(None, 0) & 0xffffffff
    if hr_u32 not in (0, 1, 0x80010106):
        raise OSError(hr_u32, "CoInitializeEx failed")
    try:
        yield
    finally:
        if hr_u32 in (0, 1):
            ole.CoUninitialize()


def _monitor(left: int, top: int, width: int, height: int) -> tuple[int, wt.RECT]:
    class Info(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("bounds", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]

    user = ct.WinDLL("user32", use_last_error=True)
    user.MonitorFromRect.argtypes = [ct.POINTER(wt.RECT), wt.DWORD]
    user.MonitorFromRect.restype = wt.HANDLE
    user.GetMonitorInfoW.argtypes = [wt.HANDLE, ct.c_void_p]
    user.GetMonitorInfoW.restype = wt.BOOL
    rect = wt.RECT(left, top, left + width, top + height)
    handle = user.MonitorFromRect(ct.byref(rect), 0)
    info = Info(ct.sizeof(Info))
    if not handle or not user.GetMonitorInfoW(wt.HANDLE(handle), ct.byref(info)):
        raise OSError("No covering monitor")
    return handle, info.bounds


def _com_method(ptr: ct.c_void_p, index: int, *args: Any) -> Any:
    table = ct.cast(ptr, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    return ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, *args)(table[index])


def _own(stack: ExitStack, obj: Any) -> Any:
    _TRACKER.acquire()
    stack.callback(_TRACKER.release)
    stack.callback(_close, obj)
    return obj


class _Runtime:
    def device(self, stack: ExitStack) -> Any:
        from winrt.windows.graphics.directx.direct3d11.interop import (
            create_direct3d11_device_from_dxgi_device,
        )

        device, context, dxgi = ct.c_void_p(), ct.c_void_p(), ct.c_void_p()
        # Register before acquisition so even partial failures unwind.
        def release(ptr: ct.c_void_p) -> None:
            if ptr.value:
                _com_method(ptr, 2)(ptr)

        for ptr in (device, context, dxgi):
            stack.callback(release, ptr)
        d3d11 = ct.OleDLL("d3d11")
        create = d3d11.D3D11CreateDevice
        create.argtypes = [
            ct.c_void_p, ct.c_uint, ct.c_void_p, ct.c_uint, ct.c_void_p, ct.c_uint,
            ct.c_uint, ct.POINTER(ct.c_void_p), ct.c_void_p, ct.POINTER(ct.c_void_p),
        ]
        create(None, 1, None, 0x20, None, 0, 7, ct.byref(device), None, ct.byref(context))
        iid = ct.create_string_buffer(uuid.UUID("54ec77fa-1377-44e6-8c32-88fd5f44c84c").bytes_le)
        hr = _com_method(device, 0, ct.c_void_p, ct.c_void_p)(device, iid, ct.byref(dxgi))
        if hr < 0:
            raise OSError(hr, "QueryInterface(IDXGIDevice)")
        # PyWinRT owns the ABI reference from CreateDirect3D11DeviceFromDXGIDevice.
        return create_direct3d11_device_from_dxgi_device(dxgi.value)

    def item(self, display: Any) -> Any:
        from winrt.windows.graphics.capture.interop import create_for_monitor

        handle, _ = _monitor(int(display.x), int(display.y), int(display.width_pt), int(display.height_pt))
        # The projection scopes IGraphicsCaptureItemInterop.CreateForMonitor.
        return create_for_monitor(handle)

    def pool(self, device: Any, item: Any) -> Any:
        from winrt.windows.graphics.capture import Direct3D11CaptureFramePool
        from winrt.windows.graphics.directx import DirectXPixelFormat

        return Direct3D11CaptureFramePool.create_free_threaded(
            device, DirectXPixelFormat(87), 1, item.size)  # DXGI_FORMAT_B8G8R8A8_UNORM

    def copy(self, surface: Any, timeout_s: float) -> Any:
        from winrt.windows.graphics.imaging import SoftwareBitmap
        return _await_operation(SoftwareBitmap.create_copy_from_surface_async(surface), timeout_s)


def _acquire_frame(display: Any, timeout_s: float, hooks: Any) -> WGCFrame:
    with _com_mta_scope(), ExitStack() as stack:
        device = _own(stack, hooks.device(stack))
        item = _own(stack, hooks.item(display))
        pool = _own(stack, hooks.pool(device, item))
        session = _own(stack, pool.create_capture_session(item))
        for attr in ("is_border_required", "is_cursor_capture_enabled"):
            with suppress(Exception):
                setattr(session, attr, False)
        ready = threading.Event()
        token = pool.add_frame_arrived(lambda *_: ready.set())

        def unsubscribe() -> None:
            with suppress(Exception):
                pool.remove_frame_arrived(token)

        stack.callback(unsubscribe)
        session.start_capture()
        if not ready.wait(timeout_s):
            raise TimeoutError("WGC frame timed out")
        frame = _own(stack, pool.try_get_next_frame())
        if frame is None:
            raise CaptureError("Empty WGC frame")
        surface = _own(stack, frame.surface)
        bitmap = hooks.copy(surface, timeout_s)
        _TRACKER.acquire()
        try:
            return WGCFrame(bitmap, bitmap.pixel_width, bitmap.pixel_height, on_close=_TRACKER.release)
        except BaseException:
            _close(bitmap)
            _TRACKER.release()
            raise


def _capture_monitor_wgc(display: DisplayGeometry, timeout_s: float = 1., *, hooks: Any = None) -> WGCFrame:
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wgc")
    future = worker.submit(_acquire_frame, display, timeout_s, hooks or _Runtime())
    try:
        return future.result(timeout=max(timeout_s * 3.0, timeout_s + 1.0))
    except TimeoutError:
        if future.done():
            raise
        future.cancel()
        raise TimeoutError("WGC capture worker timed out")
    finally:
        worker.shutdown(wait=future.done(), cancel_futures=True)


def _capture_region_wgc(left: int, top: int, width: int, height: int, timeout_s: float = 1.,
                        *, hooks: Any = None) -> WGCFrame:
    from types import SimpleNamespace

    _, bounds = _monitor(left, top, width, height)
    if (left < bounds.left or top < bounds.top or left + width > bounds.right
            or top + height > bounds.bottom):
        raise CaptureError("Region spans displays")
    display = SimpleNamespace(x=bounds.left, y=bounds.top, width_pt=bounds.right-bounds.left,
                              height_pt=bounds.bottom-bounds.top)
    with _capture_monitor_wgc(display, timeout_s, hooks=hooks) as frame:
        x, y = left - bounds.left, top - bounds.top
        return WGCFrame(image=frame.image.crop((x, y, x + width, y + height)))


class WGCBackend(MSSBackend):
    name = "wgc"
    supports_wgc_frame = True

    def __init__(self, *, allow_fallback: bool = True, capture_timeout_s: float = .8):
        super().__init__()
        self.allow_fallback = allow_fallback
        self.capture_timeout_s = capture_timeout_s
        self.degraded = self._logged_fallback = self._closed = self._used_mss = False
        self.last_fallback_reason: str | None = None
        self._capture_lock = threading.Lock()

    def _fallback(self, exc: Exception) -> None:
        self.degraded = True
        self.last_fallback_reason = str(exc) or type(exc).__name__
        if not self.allow_fallback:
            raise CaptureError(self.last_fallback_reason) from exc
        if not self._logged_fallback:
            _LOG.warning("WGC falling back to MSS: %s", self.last_fallback_reason)
            self._logged_fallback = True

    def _ready(self) -> bool:
        if self._closed:
            raise CaptureError("WGC backend closed")
        if self.degraded and not self.allow_fallback:
            raise CaptureError(self.last_fallback_reason)
        if not self.degraded and not is_wgc_supported():
            self._fallback(CaptureError("WGC unavailable"))
        return not self.degraded

    def grab_frame(self, display: DisplayGeometry, max_edge: int | None = None) -> WGCFrame | None:
        if self._ready():
            if not self._capture_lock.acquire(blocking=False):
                self._fallback(CaptureError("WGC capture already in flight"))
                return None
            try:
                return _capture_monitor_wgc(display, self.capture_timeout_s)
            except Exception as exc:
                self._fallback(exc)
            finally:
                self._capture_lock.release()
        return None

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        frame = self.grab_frame(display, max_edge)
        if frame is not None:
            try:
                with frame:
                    return downscale(frame.image, max_edge)
            except Exception as exc:
                self._fallback(exc)
        self._used_mss = True
        return super().grab(display, max_edge)

    def grab_region(self, left: int, top: int, width: int, height: int, max_edge: int) -> Image.Image:
        if self._ready():
            if not self._capture_lock.acquire(blocking=False):
                self._fallback(CaptureError("WGC capture already in flight"))
            else:
                try:
                    with _capture_region_wgc(left, top, width, height, self.capture_timeout_s) as frame:
                        return downscale(frame.image, max_edge)
                except Exception as exc:
                    self._fallback(exc)
                finally:
                    self._capture_lock.release()
        self._used_mss = True
        return super().grab_region(left, top, width, height, max_edge)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._used_mss:
                self.close_current_thread_handle()

    def __enter__(self) -> WGCBackend:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


atexit.register(MSSBackend.close_current_thread_handle)
