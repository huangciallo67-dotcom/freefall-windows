"""Headless Phase 3 coverage. All desktop and WinRT boundaries are fakes."""
import ast
import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from freefall.capture import backends, frame_diff as diff, ocr_win as ocr
from freefall.capture import wgc_win as wgc, winrt_ocr_native as native


@pytest.fixture
def screen(monkeypatch):
    monkeypatch.setattr(ocr, "sys", NS(platform="win32"))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    monkeypatch.setattr(ocr, "_run_winrt_pass", Mock(side_effect=lambda img: [
        ocr.OCRBox("确定", (0, 0, 40, 20))]))
    return Image.new("RGB", (320, 180))


def test_diff_thresholds(screen):
    thumb = diff.compute_thumbnail(screen)
    screen.putpixel((10, 10), (255, 255, 255))
    pixel = diff.compare_thumbnails(thumb, diff.compute_thumbnail(screen))
    assert pixel.changed and pixel.peak_diff >= 25 and pixel.mean_diff < 1.5
    popup = thumb.copy()
    popup.paste((7, 7, 7), (20, 15, 40, 30))
    metrics = diff.compare_thumbnails(thumb, popup)
    assert metrics.changed and metrics.block_max_diff == 7 and metrics.mean_diff < 1.5
    assert diff.compare_thumbnails(None, thumb).changed
    assert diff.compare_thumbnails(screen, thumb).changed


def test_cache_jitter_and_popup(screen):
    def hit():
        return ocr.find_text_on_image(screen, "确定").cache_hit

    assert not hit() and hit()
    screen.paste((2, 2, 2), (0, 0, 120, 90))
    assert hit() and ocr._run_winrt_pass.call_count == 1
    stats = ocr._OCR_CACHE._diff.stats()
    assert stats["exact_hits"] == stats["diff_hits"] == 1
    screen.paste("white", (50, 50, 80, 80))
    assert not hit() and hit()
    screen.putpixel((10, 10), (255, 255, 255))
    assert not hit() and ocr._run_winrt_pass.call_count == 3


def test_scope_and_expiry(screen, monkeypatch):
    clock = Mock(return_value=0.)
    monkeypatch.setattr(ocr, "time", NS(monotonic=clock, perf_counter=clock))
    options = {}

    def hit(**kwargs):
        return ocr.find_text_on_image(screen, "确定", **options, **kwargs).cache_hit

    assert not hit() and hit()
    for change in (dict(hwnd=4), dict(dpi_scale=1.5), dict(mode="explorer"),
                   dict(focus_rect=(1, 1, 200, 100))):
        options.update(change)
        assert not hit() and hit()
    assert not hit(bypass_cache=True)
    clock.return_value = 2.5
    assert not hit() and hit()
    ocr.invalidate_cache()
    assert not hit() and ocr._OCR_CACHE._diff.stats()["invalidations"] == 1


def test_detector_concurrent_lru_generation():
    detector = diff.FrameDiffDetector(lock=threading.RLock(), max_entries=8)
    thumb = Image.new("RGB", (20, 20))

    def cycle(i):
        detector.put(i, "a", thumb, [i], now=0)
        boxes, metrics = detector.get(i, "a", thumb, now=1)
        assert boxes == [i] and not metrics.changed

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(cycle, range(8)))
    detector.get(0, "a", thumb, now=1)
    cycle(8)
    assert detector.get(0, "a", thumb, now=1)[0] == [0]
    assert len(detector._entries) == 8
    assert detector.invalidate() == 1
    detector.put(0, "a", thumb, [], now=1, generation=0)
    assert detector.get(0, "a", thumb, now=1) == (None, None)


@pytest.fixture
def projection(monkeypatch):
    bitmap = Mock(bitmap_pixel_format=1)
    factory = Mock()
    factory.create_copy_from_buffer.return_value = factory.convert.return_value = bitmap
    writer = Mock()
    writer.detach_buffer.return_value = b"buffer"
    engine = Mock()
    word = NS(text="确定", bounding_rect=NS(x=1.12, y=2., width=20., height=10.))
    engine.recognize_async = AsyncMock(return_value=NS(lines=[NS(text=word.text, words=[word])]))
    modules = {
        "graphics.imaging": NS(BitmapPixelFormat=NS(BGRA8=1), SoftwareBitmap=factory,
                               BitmapAlphaMode=NS(PREMULTIPLIED=2)),
        "storage.streams": NS(DataWriter=lambda: writer),
        "globalization": NS(Language=str),
        "media.ocr": NS(OcrEngine=NS(is_language_supported=lambda lang: lang == "zh-Hans-CN",
                                      try_create_from_language=lambda lang: engine)),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, "winrt.windows." + name, module)
    monkeypatch.setattr(native, "_NATIVE", native.NativeWinRTOCREngine())
    monkeypatch.setattr(native, "is_native_winrt_ocr_available", lambda: True)
    forbidden = Mock(side_effect=AssertionError("Unexpected file or process"))
    monkeypatch.setattr(ocr.tempfile, "mkstemp", forbidden)
    monkeypatch.setattr(Image.Image, "save", forbidden)
    monkeypatch.setattr(ocr.subprocess, "Popen", forbidden)
    yield NS(bitmap=bitmap, engine=engine, writer=writer, factory=factory)
    forbidden.assert_not_called()


def test_zero_copy_and_scaled(projection):
    source = Mock(bitmap_pixel_format=1)
    with wgc.WGCFrame(source, image=Image.new("RGB", (20, 10))) as frame:
        img = frame.attach_to_image(frame.image)
        assert native.recognize_frame_or_image(frame)[0]["words"][0]["x"] == 1.1
        assert ocr._read_region(img, (0, 0, 20, 10), "winrt_full", 20)[0].text == "确定"
        assert projection.engine.recognize_async.call_args.args[0] is source
        projection.factory.create_copy_from_buffer.assert_not_called()
        ocr._read_region(img, (0, 0, 20, 10), "winrt_full", 10)
        assert projection.engine.recognize_async.call_args.args[0] is projection.bitmap
        source.close.assert_not_called()
    assert img._wgc_bitmap is None
    source.close.assert_called_once()


@pytest.mark.parametrize("fail", [False, True])
def test_memory_ocr(projection, fail):
    img = Image.new("RGB", (1, 1), (1, 2, 3))
    if fail:
        projection.engine.recognize_async.side_effect = TimeoutError()
        with pytest.raises(TimeoutError):
            ocr._run_winrt_pass(img)
    else:
        assert ocr._run_winrt_pass(img)[0].text == "确定"
    projection.writer.write_bytes.assert_called_once_with(bytes([3, 2, 1, 255]))
    projection.factory.create_copy_from_buffer.assert_called_once_with(b"buffer", 1, 1, 1, 2)
    projection.writer.close.assert_called_once()
    projection.bitmap.close.assert_called_once()


def test_convert_in_running_loop(projection):
    source = Mock(bitmap_pixel_format=2)

    async def run():
        return native.recognize_software_bitmap(source)

    assert asyncio.run(run())[0]["text"] == "确定"
    projection.factory.convert.assert_called_once_with(source, 1)
    source.close.assert_not_called()
    projection.bitmap.close.assert_called_once()


@pytest.mark.parametrize("available", [True, False])
def test_worker_fallback(monkeypatch, available, caplog):
    monkeypatch.setattr(native, "is_native_winrt_ocr_available", lambda: available)
    monkeypatch.setattr(native, "recognize_pil_image", Mock(side_effect=RuntimeError("bad runtime")))
    monkeypatch.setattr(ocr, "_NATIVE_WARNED", False)
    worker = Mock()
    worker.recognize_file.return_value = []
    monkeypatch.setattr(ocr, "_worker", lambda: worker)
    for _ in range(2):
        assert ocr._run_winrt_pass(Image.new("RGB", (10, 10))) == []
    assert worker.recognize_file.call_count == 2
    assert caplog.text.count("PowerShell fallback") == 1
    assert not worker.recognize_file.call_args.args[0].exists()


def test_timeout_reset(monkeypatch):
    monkeypatch.setattr(native, "reset_native_ocr", Mock())
    monkeypatch.setattr(ocr, "_WORKER", Mock())
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    assert ocr._bounded(Mock(side_effect=TimeoutError()), 1).status == "timeout"
    native.reset_native_ocr.assert_called_once()


def test_factory(monkeypatch):
    monkeypatch.setattr(backends, "sys", NS(platform="win32"))
    monkeypatch.delenv("FREEFALL_CAPTURE_BACKEND", raising=False)
    monkeypatch.setattr(backends, "is_wgc_supported", lambda: True)
    assert isinstance(backends.make_backend(), backends.WGCBackend)
    assert isinstance(backends.make_backend("wgc"), backends.MSSBackend)
    monkeypatch.setenv("FREEFALL_CAPTURE_BACKEND", "mss")
    assert type(backends.make_backend()) is backends.MSSBackend
    monkeypatch.setattr(backends, "is_wgc_supported", lambda: False)
    monkeypatch.delenv("FREEFALL_CAPTURE_BACKEND")
    assert type(backends.make_backend()) is backends.MSSBackend
    monkeypatch.setenv("FREEFALL_CAPTURE_BACKEND", "wgc")
    assert isinstance(backends.make_backend(), wgc.WGCBackend)
    monkeypatch.setattr(backends, "sys", NS(platform="linux"))
    with pytest.raises(backends.CaptureError, match="Windows-only"):
        backends.make_backend("wgc")


@pytest.mark.parametrize("error", [None, PermissionError("protected"), OSError("headless")])
@pytest.mark.parametrize("region", [False, True])
def test_degrade(monkeypatch, error, region, caplog):
    monkeypatch.setattr(wgc, "is_wgc_supported", lambda: error is not None)
    monkeypatch.setattr(wgc, "_capture_monitor_wgc", Mock(side_effect=error))
    monkeypatch.setattr(wgc, "_capture_region_wgc", Mock(side_effect=error))
    img = Image.new("RGB", (10, 10))
    monkeypatch.setattr(backends.MSSBackend, "grab_region", Mock(return_value=img))
    display = NS(x=0, y=0, width_pt=10, height_pt=10)
    with wgc.WGCBackend() as backend:
        for _ in range(2):
            assert (backend.grab_region(0, 0, 10, 10, 10) if region else backend.grab(display, 10)) is img
        assert backend.degraded and backend.last_fallback_reason
    assert caplog.text.count("falling back") == 1


@pytest.mark.parametrize("case", ["grab", "lease", "timeout", "failure"])
def test_resources(monkeypatch, case):
    device, item, pool, session, frame, surface = [Mock() for _ in range(6)]
    raw = Mock(spec=["Release"])
    bitmap = Mock(pixel_width=4, pixel_height=4)
    pool.create_capture_session.return_value = session
    pool.try_get_next_frame.return_value = frame
    frame.surface = surface
    if case != "timeout":
        pool.add_frame_arrived.side_effect = lambda callback: callback() or 42
    else:
        pool.add_frame_arrived.return_value = 42
    hooks = NS(device=lambda stack: (stack.callback(raw.Release), device)[1],
               item=lambda display: item, pool=lambda *_: pool,
               copy=Mock(return_value=bitmap, side_effect=OSError("lost") if case == "failure" else None))
    monkeypatch.setattr(wgc, "_Runtime", lambda: hooks)
    monkeypatch.setattr(wgc, "is_wgc_supported", lambda: True)
    monkeypatch.setitem(sys.modules, "winrt.windows.storage.streams", NS(Buffer=bytearray))
    backend = wgc.WGCBackend(allow_fallback=False, capture_timeout_s=.01)
    if case == "grab":
        assert backend.grab(None, 4).size == (4, 4)
    elif case == "lease":
        with backend.grab_frame(None) as lease:
            assert wgc._TRACKER.active_count == 1
        lease.close()
        with pytest.raises(RuntimeError):
            lease.to_pil()
    else:
        with pytest.raises(backends.CaptureError) as exc:
            backend.grab_frame(None)
        assert isinstance(exc.value.__cause__, TimeoutError if case == "timeout" else OSError)
    backend.close()
    backend.close()
    assert wgc._TRACKER.snapshot() == {"active_handles": 0}
    pool.remove_frame_arrived.assert_called_once_with(42)
    raw.Release.assert_called_once()
    for handle in (device, item, pool, session):
        handle.close.assert_called_once()
    if case != "timeout":
        surface.close.assert_called_once()
        frame.close.assert_called_once()
    if case in ("grab", "lease"):
        bitmap.close.assert_called_once()


def test_cli_and_spec():
    from freefall import cli

    assert cli.build_parser().parse_args(["run", "--capture-backend", "wgc"]).capture_backend == "wgc"
    spec = (Path(__file__).parents[1] / "packaging/freefall.spec").read_text(encoding="utf-8")
    ast.parse(spec)
    for name in ("graphics.capture", "graphics.directx.direct3d11", "media.ocr", "graphics.imaging"):
        assert "winrt.windows." + name in spec


def test_doctor(monkeypatch, capsys):
    from freefall import agents, cli
    from freefall.capture import displays

    args = cli.build_parser().parse_args(["doctor"])
    cfg = Mock(key_envs={}, api_key_source=Mock(return_value=None))
    monkeypatch.setattr(cli, "sys", NS(platform="win32"))
    monkeypatch.setattr(cli, "_config_from_args", lambda _: cfg)
    monkeypatch.setattr(cli, "_local_servers", AsyncMock(return_value=[]))
    for name in ("_perm_checks", "selected_key_report", "doctor_fixes", "doctor_notes", "_host_app", "_port_open"):
        monkeypatch.setattr(cli, name, Mock(return_value=[]))
    for name in ("pointer_check", "chatgpt_plan_check"):
        monkeypatch.setattr(cli, name, Mock(return_value=("offline", None)))
    monkeypatch.setattr(displays, "list_displays", lambda: [])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))
    tri = NS(status=lambda: {"antigravity": {"api_connected": False, "desktop_windows": []}})
    monkeypatch.setattr(agents, "TriAgentController", lambda cfg: tri)
    monkeypatch.setattr(wgc, "is_wgc_supported", lambda: False)
    monkeypatch.setattr(native, "is_native_winrt_ocr_available", lambda: False)
    assert cli.cmd_doctor(args) == 0
    output = capsys.readouterr().out
    assert "Capture backend: MSS" in output and "Windows OCR:     PowerShell" in output


def test_native_warmup(projection, monkeypatch):
    monkeypatch.setattr(ocr, "sys", NS(platform="win32"))
    monkeypatch.setattr(ocr, "_WORKER", Mock())
    monkeypatch.setattr(ocr, "_get_rapid_ocr", Mock())
    ocr.warm_up_ocr()
    assert native._NATIVE._engine is projection.engine
    ocr._WORKER._ensure_started.assert_not_called()
    native.reset_native_ocr()
    assert native._NATIVE._engine is None


@pytest.mark.parametrize("hr", [0, 1, -2147417850])
def test_apartment_balance(hr, monkeypatch):
    ole = Mock()
    ole.CoInitializeEx.return_value = hr
    monkeypatch.setattr(wgc, "sys", NS(platform="win32"))
    monkeypatch.setattr(wgc, "ct", NS(windll=NS(ole32=ole)))
    with pytest.raises(ValueError):
        with wgc._com_mta_scope():
            raise ValueError
    ole.CoInitializeEx.assert_called_once_with(None, 0)
    assert ole.CoUninitialize.call_count == int(hr in (0, 1))


def test_region_negative_origin(monkeypatch):
    image = Image.new("RGB", (40, 30))
    image.putpixel((10, 5), (1, 2, 3))
    bitmap = Mock()
    frame = wgc.WGCFrame(bitmap, image=image)
    bounds = NS(left=-40, top=0, right=0, bottom=30)
    monkeypatch.setattr(wgc, "_monitor", lambda *_: (3, bounds))
    monkeypatch.setattr(wgc, "_capture_monitor_wgc", Mock(return_value=frame))
    monkeypatch.setattr(wgc, "is_wgc_supported", lambda: True)
    with wgc.WGCBackend() as backend:
        region = backend.grab_region(-30, 5, 12, 10, 12)
        assert region.size == (12, 10) and region.getpixel((0, 0)) == (1, 2, 3)
    bitmap.close.assert_called_once()


def test_disable_flags(monkeypatch):
    for module in (native, wgc):
        monkeypatch.setattr(module, "sys", NS(platform="win32"))
    monkeypatch.setenv("FREEFALL_DISABLE_WGC", "1")
    monkeypatch.setenv("FREEFALL_DISABLE_NATIVE_OCR", "1")
    assert not native.is_native_winrt_ocr_available()
    assert not wgc.is_wgc_supported()


def test_subtle_small_text_change_invalidates_diff():
    base = Image.new("RGB", (160, 90), (0, 0, 0))
    subtle = base.copy()
    # 10x4 subtle anti-aliased HUD text shift (intensity 12) must not be silently skipped.
    subtle.paste((12, 12, 12), (40, 30, 50, 34))
    metrics = diff.compare_thumbnails(base, subtle)
    assert metrics.changed and metrics.peak_diff == 12 and metrics.mean_diff < 1.5


def test_borrow_bitmap_defers_close_until_ocr_finishes():
    bitmap = Mock()
    released = []
    frame = wgc.WGCFrame(bitmap, 20, 10, on_close=lambda: released.append(True))
    with frame.borrow_bitmap() as borrowed:
        assert borrowed is bitmap
        frame.close()
        # Still pinned by in-flight reader: must not close native bitmap yet.
        bitmap.close.assert_not_called()
        assert not released
    bitmap.close.assert_called_once()
    assert released == [True]


def test_wgc_inflight_lock_falls_back_without_pileup(monkeypatch):
    img = Image.new("RGB", (10, 10))
    monkeypatch.setattr(wgc, "is_wgc_supported", lambda: True)
    monkeypatch.setattr(backends.MSSBackend, "grab_region", Mock(return_value=img))
    backend = wgc.WGCBackend(allow_fallback=True)
    backend._capture_lock.acquire()
    try:
        display = NS(x=0, y=0, width_pt=10, height_pt=10)
        assert backend.grab(display, 10) is img
        assert backend.degraded and "in flight" in (backend.last_fallback_reason or "")
    finally:
        backend._capture_lock.release()
        backend.close()


def test_closed_wgc_frame_powershell_fallback_does_not_crash(monkeypatch):
    monkeypatch.setattr(native, "is_native_winrt_ocr_available", lambda: False)
    frame = wgc.WGCFrame(Mock(), 20, 10)
    frame.close()
    assert ocr._run_winrt_pass(frame) == []
