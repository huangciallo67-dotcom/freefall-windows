import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from freefall.capture import ocr_win as ocr


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(ocr, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ocr, "_OCR_CACHE", ocr.OCRFrameCache())
    monkeypatch.setattr(ocr, "_RAPID_FAST", None)
    monkeypatch.setattr(ocr, "_RAPID_HI", None)
    monkeypatch.setattr(ocr, "_RAPID_UNAVAILABLE", False)
    monkeypatch.setattr(ocr, "_run_winrt_pass", Mock(return_value=[]))
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", SimpleNamespace(RapidOCR=Mock()))


def test_ocr_tier_order_winrt_before_rapidocr():
    pytest.importorskip("numpy")
    image = Image.new("RGB", (320, 180))
    factory = sys.modules["rapidocr_onnxruntime"].RapidOCR
    factory.return_value.return_value = ([([[0, 0], [40, 0], [40, 20], [0, 20]], "确定", 0.99)], None)
    ocr._run_winrt_pass.return_value = [ocr.OCRBox("确定", (0, 0, 40, 20))]
    assert ocr.find_text_on_image(image, "确定").tier == "winrt_full"
    factory.assert_not_called()
    ocr._run_winrt_pass.return_value = []
    assert ocr.find_text_on_image(image, "确定", bypass_cache=True).tier == "rapid_fast"
    assert ocr._run_winrt_pass.call_count == 2
    assert factory.call_args.kwargs["rec_batch_num"] <= 6
    factory.return_value.assert_called_once()


def test_wide_kerning_stitching_and_subspan_bbox():
    boxes = [ocr.OCRBox(c, (i * 44, 0, i * 44 + 20, 20)) for i, c in enumerate("开始游戏")]
    hit = ocr.match_ocr_boxes("开始游戏", boxes)
    assert hit.match_type == "stitched_exact" and hit.center == (76, 10)
    line = ocr.OCRBox("设置 开始游戏", (0, 0, 300, 30))
    assert ocr.match_ocr_boxes("开始游戏", [line]).center == (200, 15)


def test_wide_kerning_does_not_merge_distant_buttons():
    boxes = [ocr.OCRBox("取消", (0, 0, 40, 20)), ocr.OCRBox("确定", (400, 0, 440, 20))]
    assert ocr.match_ocr_boxes("取消确定", boxes) is None


def test_winrt_pinyin_homophone_and_fuzzy_match():
    for query, word, kind in [("确定", "确顶", "pinyin_exact"), ("开始", "开四", "pinyin_fuzzy"),
                              ("声音", "声英", "pinyin_fuzzy")]:
        boxes = ocr._win_boxes([{"words": [{"t": word, "w": 40, "h": 20}]}])
        hit = ocr.match_ocr_boxes(query, boxes)
        if importlib.util.find_spec("pypinyin"):
            assert hit and hit.match_type == kind
        else:
            assert hit is None


def test_ocr_frame_cache_hit_miss_and_ttl(monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(ocr, "time", SimpleNamespace(monotonic=clock, perf_counter=clock))
    ocr._run_winrt_pass.return_value = [ocr.OCRBox("确定", (0, 0, 40, 20))]
    image = Image.new("RGB", (320, 180))

    def cached():
        return ocr.find_text_on_image(image, "确定").cache_hit

    assert not cached() and cached()
    image.putpixel((10, 10), (255, 255, 255))
    assert not cached() and cached()
    clock.return_value = ocr._OCR_CACHE.ttl_s + 0.01
    assert not cached() and cached()
    ocr.clear_ocr_cache()
    assert not cached()
    assert ocr._run_winrt_pass.call_count == 4


def test_rapidocr_downscales_hires_frame_and_maps_coordinates_precisely():
    pytest.importorskip("numpy")
    seen_shapes = []
    factory = sys.modules["rapidocr_onnxruntime"].RapidOCR

    def fake_rapid(arr, use_cls=False):
        seen_shapes.append(arr.shape)
        if arr.shape == (800, 1280, 3):
            return ([([[587.5, 600.0], [740.0, 600.0], [740.0, 640.0], [587.5, 640.0]], "START", 0.98)], None)
        if arr.shape == (600, 800, 3):
            return ([([[100, 200], [180, 200], [180, 240], [100, 240]], "START", 0.97)], None)
        if arr.shape == (536, 1280, 3):
            return ([([[640, 268], [768, 268], [768, 300], [640, 300]], "START", 0.96)], None)
        return ([], None)

    factory.return_value.side_effect = fake_rapid

    # 1. Direct _run_rapid_pass downscales 2560x1600 -> 1280x800 and maps bbox accurately back.
    hi = Image.new("RGB", (2560, 1600))
    boxes = ocr._bounded(lambda: ocr._run_rapid_pass(hi, high_res=False), 2.0)
    assert seen_shapes[-1] == (800, 1280, 3)
    assert [(b.text, b.bbox) for b in boxes] == [("START", (1175, 1200, 1480, 1280))]

    # 2. Small 800x600 frame is never upscaled.
    small = Image.new("RGB", (800, 600))
    small_boxes = ocr._bounded(lambda: ocr._run_rapid_pass(small, high_res=False), 2.0)
    assert seen_shapes[-1] == (600, 800, 3)
    assert [(b.text, b.bbox) for b in small_boxes] == [("START", (100, 200, 180, 240))]

    # 3. Ultrawide 3440x1440 uses actual rounded work dimensions for exact back-projection.
    wide = Image.new("RGB", (3440, 1440))
    wide_boxes = ocr._bounded(lambda: ocr._run_rapid_pass(wide, high_res=True), 2.0)
    assert seen_shapes[-1] == (536, 1280, 3)
    assert wide_boxes[0].bbox == (1720, 720, 2064, 806)

    # 4. End-to-end find_text_on_image fallback runs both rapid_fast and rapid_high at <=1280px.
    seen_shapes.clear()
    calls = [0]

    def fast_miss_high_hit(arr, use_cls=False):
        seen_shapes.append(arr.shape)
        calls[0] += 1
        if calls[0] == 1:
            return ([], None)
        return ([([[588, 600], [740, 600], [740, 640], [588, 640]], "START", 0.98)], None)

    factory.return_value.side_effect = fast_miss_high_hit
    hit = ocr.find_text_on_image(hi, "START", bypass_cache=True)
    assert hit is not None and hit.tier == "rapid_high"
    assert hit.bbox == (1176, 1200, 1480, 1280)
    assert seen_shapes == [(800, 1280, 3), (800, 1280, 3)]
