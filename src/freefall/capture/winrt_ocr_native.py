"""Optional in-process Windows OCR. Keep all projections lazy."""
from __future__ import annotations

import asyncio
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from importlib import import_module
from typing import Any

from PIL import Image


def is_native_winrt_ocr_available() -> bool:
    if sys.platform != "win32" or os.getenv("FREEFALL_DISABLE_NATIVE_OCR") == "1":
        return False
    try:
        for name in ("media.ocr", "graphics.imaging", "storage.streams", "globalization"):
            import_module("winrt.windows." + name)
        return True
    except Exception:
        return False


def _await_operation(op: Any, timeout_s: float = 4.) -> Any:
    async def wait():
        return await asyncio.wait_for(op, timeout_s)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(wait())
    with ThreadPoolExecutor(max_workers=1) as helper:
        return helper.submit(asyncio.run, wait()).result()


class NativeWinRTOCREngine:
    _await_operation = staticmethod(_await_operation)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._generation = 0
        self._engine: Any = None

    def _get_engine(self) -> Any:
        # Reset must not wait for a blocked language-pack or COM activation.
        with self._init_lock:
            with self._lock:
                if self._engine is not None:
                    return self._engine
                generation = self._generation
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine

            lang = Language("zh-Hans-CN")
            engine = None
            if OcrEngine.is_language_supported(lang):
                engine = OcrEngine.try_create_from_language(lang)
            if engine is None:
                engine = OcrEngine.try_create_from_user_profile_languages()
            if engine is None:
                raise RuntimeError("No Windows OCR language installed")
            with self._lock:
                if generation != self._generation:
                    if hasattr(engine, "close"):
                        with suppress(Exception):
                            engine.close()
                    raise TimeoutError("OCR initialization cancelled")
                self._engine = engine
                return engine

    def recognize_software_bitmap(self, software_bitmap: Any, *,
                                  timeout_s: float = 4.) -> list[dict[str, Any]]:
        from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap

        target = software_bitmap
        if target.bitmap_pixel_format != BitmapPixelFormat.BGRA8:
            target = SoftwareBitmap.convert(target, BitmapPixelFormat.BGRA8)
        try:
            op = self._get_engine().recognize_async(target)
            result = self._await_operation(op, timeout_s)
            lines = []
            for line in result.lines:
                words = []
                for word in line.words:
                    r = word.bounding_rect
                    words.append(dict(t=word.text, x=round(r.x, 1), y=round(r.y, 1),
                                      w=round(r.width, 1), h=round(r.height, 1)))
                lines.append(dict(text=line.text, words=words))
            return lines
        finally:
            if target is not software_bitmap:
                target.close()

    def recognize_pil_image(self, img: Image.Image, *, timeout_s: float = 4.) -> list[dict[str, Any]]:
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter

        writer = DataWriter()
        try:
            writer.write_bytes(img.convert("RGBA").tobytes("raw", "BGRA"))
            buf = writer.detach_buffer()
        finally:
            writer.close()
        bitmap = SoftwareBitmap.create_copy_from_buffer(
            buf, BitmapPixelFormat.BGRA8, img.width, img.height, BitmapAlphaMode.PREMULTIPLIED)
        try:
            return self.recognize_software_bitmap(bitmap, timeout_s=timeout_s)
        finally:
            bitmap.close()

    def reset(self) -> None:
        with self._lock:
            self._generation += 1
            self._engine = None

    close = reset


_NATIVE = NativeWinRTOCREngine()


def recognize_software_bitmap(software_bitmap: Any, *, timeout_s: float = 4.) -> list[dict[str, Any]]:
    return _NATIVE.recognize_software_bitmap(software_bitmap, timeout_s=timeout_s)


def recognize_pil_image(img: Image.Image, *, timeout_s: float = 4.) -> list[dict[str, Any]]:
    return _NATIVE.recognize_pil_image(img, timeout_s=timeout_s)


def recognize_frame_or_image(frame_or_img: Any, *, timeout_s: float = 4.) -> list[dict[str, Any]]:
    owner = getattr(frame_or_img, "_wgc_frame", None)
    if owner is None and hasattr(frame_or_img, "borrow_bitmap"):
        owner = frame_or_img
    if owner is not None and callable(getattr(owner, "borrow_bitmap", None)):
        with owner.borrow_bitmap() as bitmap:
            if bitmap is not None:
                return recognize_software_bitmap(bitmap, timeout_s=timeout_s)
    bitmap = getattr(frame_or_img, "software_bitmap", None)
    if bitmap is None:
        bitmap = getattr(frame_or_img, "_wgc_bitmap", None)
    if bitmap is not None:
        return recognize_software_bitmap(bitmap, timeout_s=timeout_s)
    return recognize_pil_image(getattr(frame_or_img, "image", frame_or_img), timeout_s=timeout_s)


def warm_up_native_ocr() -> None:
    _NATIVE._get_engine()


def reset_native_ocr() -> None:
    _NATIVE.reset()


def native_ocr_status() -> dict[str, Any]:
    available = is_native_winrt_ocr_available()
    return dict(available=available, mode="in-process WinRT (zero-copy)" if available
                else "PowerShell WinRT fallback (native OCR disabled or unavailable)")
