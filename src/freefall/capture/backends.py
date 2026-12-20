"""Screen grab backends. Each returns a PIL image already at the target size.

- ScreenCaptureKit (macOS 14+): SCScreenshotManager with an SCContentFilter
  that can exclude apps by bundle id. The GPU scales to the target size, so a
  5K display costs about the same as a 1280 px one.
- mss: portable fallback (CGWindowListCreateImage on macOS). Scales on CPU.
"""
from __future__ import annotations

import os
import sys
import threading
import time

from PIL import Image

from ..types import DisplayGeometry
from .gate import downscale, fit_size


class CaptureError(RuntimeError):
    pass


def _cgimage_to_pil(cgimage) -> Image.Image:
    import Quartz as Q

    w = Q.CGImageGetWidth(cgimage)
    h = Q.CGImageGetHeight(cgimage)
    bpr = Q.CGImageGetBytesPerRow(cgimage)
    data = Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(cgimage))
    img = Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", bpr, 1)
    return img.convert("RGB")


def _wait(fn, timeout: float = 5.0):
    """Call an ObjC API that takes a completion handler; block for its result."""
    done = threading.Event()
    box: dict = {}

    def handler(*args):
        box["args"] = args
        done.set()

    fn(handler)
    if not done.wait(timeout):
        raise CaptureError("ScreenCaptureKit timed out")
    return box["args"]


class SCKBackend:
    name = "screencapturekit"

    def __init__(self, exclude_bundle_ids: list[str] | None = None, shows_cursor: bool = True):
        import ScreenCaptureKit  # noqa: F401  (import check)

        self.exclude = set(exclude_bundle_ids or [])
        self.shows_cursor = shows_cursor
        self._filter = None
        self._filter_display: int | None = None
        self._filter_at = 0.0

    def _content(self):
        import ScreenCaptureKit as SCK

        content, error = _wait(
            lambda h: SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                False, True, h
            )
        )
        if content is None:
            raise CaptureError(f"no shareable content (Screen Recording permission?): {error}")
        return content

    def _get_filter(self, display: DisplayGeometry):
        import ScreenCaptureKit as SCK

        now = time.monotonic()
        if self._filter is not None and self._filter_display == display.display_id and now - self._filter_at < 5.0:
            return self._filter
        content = self._content()
        sc_display = next((d for d in content.displays() if int(d.displayID()) == display.display_id), None)
        if sc_display is None:
            raise CaptureError(f"display {display.display_id} not shareable")
        apps = [a for a in content.applications() if a.bundleIdentifier() in self.exclude]
        self._filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
            sc_display, apps, []
        )
        self._filter_display = display.display_id
        self._filter_at = now
        return self._filter

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        import ScreenCaptureKit as SCK

        filt = self._get_filter(display)
        w, h = fit_size(int(display.width_pt * display.scale), int(display.height_pt * display.scale), max_edge)
        cfg = SCK.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(w)
        cfg.setHeight_(h)
        cfg.setShowsCursor_(self.shows_cursor)
        cfg.setScalesToFit_(True)
        image, error = _wait(
            lambda hnd: SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(filt, cfg, hnd)
        )
        if image is None:
            raise CaptureError(f"capture failed: {error}")
        return _cgimage_to_pil(image)


class MSSBackend:
    name = "mss"
    # Controllers can construct a new backend on every step. GDI handles
    # belong to the capturing thread and survive those short-lived backends.
    _local = threading.local()

    def __init__(self) -> None:
        self._mss = None

    @classmethod
    def close_current_thread_handle(cls) -> None:
        sct = getattr(cls._local, "handle", None)
        cls._local.handle = None
        cls._local.factory = None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        return self.grab_region(int(display.x), int(display.y), int(display.width_pt),
                                int(display.height_pt), max_edge)

    def grab_region(self, left: int, top: int, width: int, height: int, max_edge: int) -> Image.Image:
        import mss

        factory = self._mss or mss.MSS
        region = dict(left=left, top=top, width=width, height=height)
        for attempt in range(2):
            sct = getattr(self._local, "handle", None)
            cached_factory = getattr(self._local, "factory", None)
            if sct is not None and cached_factory is not factory:
                self.close_current_thread_handle()
                sct = None
            try:
                if sct is None:
                    sct = factory()
                    if not hasattr(sct, "grab"):
                        # A context-only factory owns its handle's lifetime.
                        with sct as session:
                            shot = session.grab(region)
                        break
                    self._local.handle = sct
                    self._local.factory = factory
                shot = sct.grab(region)
                break
            except Exception:
                self.close_current_thread_handle()
                if attempt:
                    raise
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return downscale(img, max_edge)


def __getattr__(name: str):
    # wgc_win derives from MSSBackend and can also be imported directly.
    if name == "WGCBackend":
        from .wgc_win import WGCBackend
        return WGCBackend
    raise AttributeError(name)


def is_wgc_supported() -> bool:
    from .wgc_win import is_wgc_supported as supported
    return supported()


def make_backend(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
    errors = []
    if sys.platform == "win32":
        if exclude_bundle_ids:
            raise CaptureError("--exclude-app requires macOS. Windows captures the entire selected display.")
        if prefer in ("sck", "screencapturekit"):
            raise CaptureError("sck is macOS-only; use --capture-backend mss on Windows")
        if prefer == "auto":
            override = os.getenv("FREEFALL_CAPTURE_BACKEND", "").lower()
            if override in ("wgc", "mss"):
                prefer = override
        if prefer == "wgc" or (prefer == "auto" and is_wgc_supported()):
            from .wgc_win import WGCBackend
            return WGCBackend(allow_fallback=True)
        if prefer == "auto":
            prefer = "mss"
    elif prefer == "wgc":
        raise CaptureError("wgc is Windows-only")
    if prefer in ("auto", "sck", "screencapturekit"):
        try:
            return SCKBackend(exclude_bundle_ids)
        except Exception as exc:  # pyobjc missing or macOS < 14
            errors.append(f"sck: {exc}")
    if prefer in ("auto", "mss"):
        try:
            return MSSBackend()
        except Exception as exc:
            errors.append(f"mss: {exc}")
    raise CaptureError("; ".join(errors) or f"unknown capture backend {prefer}")
