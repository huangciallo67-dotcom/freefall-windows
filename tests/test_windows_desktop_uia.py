"""Headless unit tests for native UIA desktop icon locator and controller integration."""
from __future__ import annotations

import asyncio
import ctypes
import os
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PIL import Image

from freefall import _win32, config, instant
from freefall.act.windows import WindowsBackend
from freefall.agents import controller
from freefall.capture import desktop_uia as uia, ocr_win
from freefall.types import DisplayGeometry


def _icons() -> list[uia.DesktopIcon]:
    return [
        uia.DesktopIcon("此电脑", (0, 5, 114, 108)),
        uia.DesktopIcon("回收站", (0, 120, 114, 223)),
        uia.DesktopIcon("明日方舟.lnk", (120, 5, 234, 108)),
        uia.DesktopIcon("Limbus Company.url", (120, 120, 234, 223)),
        uia.DesktopIcon("隐藏图标", (300, 5, 414, 108), offscreen=True),
        uia.DesktopIcon("零面积", (400, 5, 400, 108)),
    ]


def test_desktop_icon_name_matching_normalization_alias_and_pinyin(monkeypatch):
    icons = _icons()
    visible = lambda _x, _y: True

    # Exact Chinese match
    hit = uia.match_desktop_icons("此电脑", icons, point_visible=visible, expand_aliases=False)
    assert hit is not None and hit.name == "此电脑" and hit.bbox == (0, 5, 114, 108) and hit.score == 1.0

    # Extension stripping (.lnk / .url) + case-insensitivity + substring
    hit_en = uia.match_desktop_icons("limbus company", icons, point_visible=visible, expand_aliases=False)
    assert hit_en is not None and hit_en.name == "Limbus Company.url" and hit_en.match_type == "exact"

    hit_sub = uia.match_desktop_icons("明日", icons, point_visible=visible, expand_aliases=False)
    assert hit_sub is not None and hit_sub.name == "明日方舟.lnk" and hit_sub.match_type == "substring"

    # Fuzzy Latin typo
    hit_typo = uia.match_desktop_icons("Lemon Bus Company", icons, point_visible=visible, expand_aliases=False)
    assert hit_typo is not None and hit_typo.name == "Limbus Company.url"

    # Alias expansion (e.g. 边狱巴士 -> Limbus Company)
    monkeypatch.setattr(
        "freefall.app_index.resolve_app_target",
        lambda q: NS(canonical_name="Limbus Company", ocr_candidates=("Limbus Company", "边狱巴士"))
        if q == "边狱巴士" else None,
    )
    hit_alias = uia.match_desktop_icons("边狱巴士", icons, point_visible=visible, expand_aliases=True)
    assert hit_alias is not None and hit_alias.name == "Limbus Company.url" and hit_alias.match_type == "alias_exact"

    # Offscreen, zero-area, single non-whitelist char, and display out-of-bounds are rejected
    assert uia.match_desktop_icons("隐藏图标", icons, point_visible=visible, expand_aliases=False) is None
    assert uia.match_desktop_icons("零面积", icons, point_visible=visible, expand_aliases=False) is None
    assert uia.match_desktop_icons("此", icons, point_visible=visible, expand_aliases=False) is None
    other_display = DisplayGeometry(2, 2560, 0, 1920, 1080, 1.0, False)
    assert uia.match_desktop_icons("此电脑", icons, display=other_display, point_visible=visible, expand_aliases=False) is None


def test_desktop_icon_ambiguous_tie_returns_none():
    dups = [
        uia.DesktopIcon("文档A", (0, 0, 100, 100)),
        uia.DesktopIcon("文档B", (120, 0, 220, 100)),
    ]
    assert uia.match_desktop_icons("文档", dups, point_visible=lambda *_: True, expand_aliases=False) is None


def test_desktop_icon_occlusion_check_window_from_point(monkeypatch):
    api = Mock()
    classes = {10: "SysListView32", 11: "Progman", 20: "Chrome_WidgetWin_1", 30: "GuideOverlay", 40: "Notepad"}
    api.GetAncestor.side_effect = lambda h, _: 11 if h == 10 else h
    api.GetClassNameW.side_effect = lambda h, buf, _n: setattr(buf, "value", classes.get(int(h), ""))
    api.IsWindowVisible.return_value = True
    api.IsIconic.return_value = False
    api.GetWindowLongW.return_value = 0

    monkeypatch.setattr(uia, "sys", NS(platform="win32"))
    monkeypatch.setattr(uia, "_desktop_user32", lambda: api)
    monkeypatch.setattr(_win32, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(_win32, "_get_dwm_attr_fn", lambda: None)
    monkeypatch.setattr(_win32, "_is_cloaked_window", lambda *_: False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", lambda *a: lambda fn: fn, raising=False)

    # 1. Desktop SysListView32 directly under point -> visible
    api.WindowFromPoint.return_value = 10
    assert uia.is_desktop_point_visible(57, 56) is True

    # 2. Overlying normal app window -> occluded!
    api.WindowFromPoint.return_value = 20
    monkeypatch.setattr(_win32, "is_overlay_window", lambda _a, h, _c=None: h == 30)
    assert uia.is_desktop_point_visible(57, 56) is False

    # 3. Covered by Freefall's own opaque exclude_rect -> occluded!
    api.WindowFromPoint.return_value = 10
    assert uia.is_desktop_point_visible(57, 56, exclude_rect=(0, 0, 200, 200)) is False

    # 4. Ignored click-through overlay with NO opaque app behind it -> visible
    api.WindowFromPoint.return_value = 30
    api.EnumWindows.side_effect = lambda cb, lp: all(cb(h, lp) for h in (30, 11))
    assert uia.is_desktop_point_visible(57, 56) is True

    # 5. Ignored click-through overlay WITH an opaque app behind it covering (57, 56) -> occluded!
    def set_rect(h, ptr):
        if int(h) == 40:
            ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = 0, 0, 800, 600
            return 1
        return 0

    api.GetWindowRect.side_effect = set_rect
    api.EnumWindows.side_effect = lambda cb, lp: all(cb(h, lp) for h in (30, 40, 11))
    assert uia.is_desktop_point_visible(57, 56) is False


def test_find_desktop_listview_hwnd_progman_and_workerw_fallback(monkeypatch):
    api = Mock()
    monkeypatch.setattr(uia, "sys", NS(platform="win32"))
    monkeypatch.setattr(uia, "_desktop_user32", lambda: api)
    monkeypatch.setattr(_win32, "ensure_dpi_aware", Mock())

    # Progman directly holds SHELLDLL_DefView -> SysListView32
    api.FindWindowW.return_value = 100
    api.FindWindowExW.side_effect = lambda parent, after, cls, _t: {
        (100, "SHELLDLL_DefView"): 101,
        (101, "SysListView32"): 102,
    }.get((parent, cls), 0)
    api.IsWindowVisible.return_value = True
    assert uia.find_desktop_listview_hwnd() == 102

    # Windows 10/11 WorkerW split: Progman has no DefView, 2nd WorkerW holds DefView -> SysListView32
    api.FindWindowExW.side_effect = lambda parent, after, cls, _t: {
        (100, None, "SHELLDLL_DefView"): 0,
        (None, None, "WorkerW"): 200,
        (200, None, "SHELLDLL_DefView"): 0,
        (None, 200, "WorkerW"): 201,
        (201, None, "SHELLDLL_DefView"): 202,
        (202, None, "SysListView32"): 203,
    }.get((parent, after, cls), 0)
    assert uia.find_desktop_listview_hwnd() == 203


def test_find_desktop_icon_graceful_fallback_on_uia_error_and_disable_flag(monkeypatch):
    monkeypatch.setattr(uia, "sys", NS(platform="win32"))
    monkeypatch.delenv("FREEFALL_DISABLE_DESKTOP_UIA", raising=False)
    # UIA COM failure must never raise; returns None so caller falls back to OCR.
    assert uia.find_desktop_icon("此电脑", icon_provider=Mock(side_effect=OSError("COM unavailable"))) is None

    monkeypatch.setenv("FREEFALL_DISABLE_DESKTOP_UIA", "1")
    assert uia.find_desktop_icon("此电脑", icon_provider=_icons, point_visible=lambda *_: True) is None


def test_invalidate_cache_clears_desktop_uia_cache(monkeypatch):
    monkeypatch.setattr(uia, "sys", NS(platform="win32"))
    monkeypatch.setattr(uia, "find_desktop_listview_hwnd", lambda: 555)
    query = Mock(return_value=_icons())
    monkeypatch.setattr(uia, "_query_desktop_icons_uia", query)
    uia.invalidate_desktop_icon_cache()

    assert len(uia.list_desktop_icons()) == 6
    assert len(uia.list_desktop_icons()) == 6
    assert query.call_count == 1
    ocr_win.invalidate_cache(reason="click")
    assert len(uia.list_desktop_icons()) == 6
    assert query.call_count == 2


@pytest.fixture
def guide_ctrl(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("unexpected physical input"))
    for obj, names in [
        (WindowsBackend, "post safe_back _dispatch"),
        (controller, "_post_click _open_drive _open_shortcut open_windows_target"),
        (_win32, "execute_window_action send_window_hotkey focus_window_at"),
        (os, "startfile"),
    ]:
        for name in names.split():
            monkeypatch.setattr(obj, name, forbidden, raising=False)
    monkeypatch.setattr(instant, "sys", NS(platform="win32"))
    monkeypatch.setattr(controller, "sys", NS(platform="win32"))
    display = DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda index: display)
    monkeypatch.setattr(ocr_win, "take_prefetched_match", Mock(return_value=None))
    yield controller.TriAgentController(config.Config(guide_duration_s=3.5))
    forbidden.assert_not_called()


def test_controller_guide_hits_desktop_uia_and_skips_ocr(guide_ctrl, monkeypatch):
    desktop = _win32.ForegroundWindowInfo(11, 11, "Progman", "Progman", 999, "Program Manager", False, "protected_shell")
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: desktop)
    monkeypatch.setattr(
        uia, "find_desktop_icon",
        lambda labels, **kw: uia.DesktopIconMatch("此电脑", "此电脑", (0, 5, 114, 108), 1.0, "exact", 6.5),
    )
    capture = Mock()
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda name: capture)
    search = Mock(side_effect=AssertionError("OCR must be skipped on UIA hit"))
    monkeypatch.setattr(ocr_win, "search_text", search)
    callback = Mock()

    res = guide_ctrl.dispatch("screen", "只给我看此电脑", guide=True, live=True, on_guide=callback)
    assert res.ok and res.channel == "guide-overlay" and not res.meta["acted"]
    assert res.meta["uia"] is True and res.meta["ocr"] is False and res.meta["tier"] == "desktop_uia"
    ann = callback.call_args.args[0]
    assert ann.bbox == (0, 5, 114, 108)
    capture.grab.assert_not_called()
    search.assert_not_called()


def test_controller_falls_back_to_ocr_when_desktop_icon_occluded_or_uia_fails(guide_ctrl, monkeypatch):
    app = _win32.ForegroundWindowInfo(22, 22, "Chrome_WidgetWin_1", "Chrome_WidgetWin_1", 999, "Browser", False, None)
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: app)
    monkeypatch.setattr(_win32, "get_active_target_window_rect", lambda: (0, 0, 2560, 1600))
    # Simulate occlusion: icon exists on desktop, but WindowFromPoint sees Chrome -> point_visible=False -> None
    monkeypatch.setattr(
        uia, "list_desktop_icons",
        lambda **kw: [uia.DesktopIcon("此电脑", (0, 5, 114, 108))],
    )
    monkeypatch.setattr(uia, "is_desktop_point_visible", lambda x, y, **kw: False)
    monkeypatch.setattr(uia, "sys", NS(platform="win32"))

    capture = Mock()
    capture.grab.return_value = Image.new("RGB", (2560, 1600))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda name: capture)
    ocr_hit = ocr_win.OCRMatch("此电脑", "此电脑", 1.0, 400, 300, 80, 24, tier="winrt_full")
    search = Mock(return_value=NS(status="ok", match=ocr_hit))
    monkeypatch.setattr(ocr_win, "search_text", search)
    callback = Mock()

    res = guide_ctrl.dispatch("screen", "只给我看此电脑", guide=True, live=True, on_guide=callback)
    assert res.ok and res.meta["ocr"] is True and not res.meta.get("uia")
    assert callback.call_args.args[0].bbox == (360, 288, 440, 312)
    search.assert_called_once()

    # Now simulate UIA throwing an exception -> must also seamlessly fall back to OCR.
    monkeypatch.setattr(uia, "list_desktop_icons", Mock(side_effect=RuntimeError("UIA COM failure")))
    callback.reset_mock()
    search.reset_mock()
    res2 = guide_ctrl.dispatch("screen", "只给我看此电脑", guide=True, live=True, on_guide=callback)
    assert res2.ok and res2.meta["ocr"] is True
    search.assert_called_once()


def test_controller_live_desktop_uia_clicks_with_smart_double_and_skips_ocr(monkeypatch):
    monkeypatch.setattr(instant, "sys", NS(platform="win32"))
    monkeypatch.setattr(controller, "sys", NS(platform="win32"))
    display = DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda index: display)
    desktop = _win32.ForegroundWindowInfo(11, 11, "Progman", "Progman", 999, "Program Manager", False, "protected_shell")
    monkeypatch.setattr(_win32, "inspect_foreground_window", lambda: desktop)
    monkeypatch.setattr(_win32, "inspect_window_at", lambda x, y: {"hwnd": 11, "uipi_blocked": False, "overlay": False})
    monkeypatch.setattr(_win32, "focus_window_at", Mock(return_value=11))
    monkeypatch.setattr(
        _win32, "decide_click_count_at",
        lambda x, y, **kw: _win32.ClickDecision(2, "desktop_icon"),
    )
    monkeypatch.setattr(
        uia, "find_desktop_icon",
        lambda labels, **kw: uia.DesktopIconMatch("此电脑", "此电脑", (0, 5, 114, 108), 1.0, "exact", 5.0),
    )
    search = Mock(side_effect=AssertionError("OCR must not run on UIA hit"))
    monkeypatch.setattr(ocr_win, "search_text", search)
    posted = []

    async def fake_post_click(executor, guard, x, y, button, count, **kw):
        posted.append((x, y, button, count))
        return True

    monkeypatch.setattr(controller, "_post_click", fake_post_click)
    monkeypatch.setattr(controller, "open_windows_target", lambda target: (False, "not shortcut"))
    monkeypatch.setattr(controller, "resolve_app_target", lambda target: None)

    ctrl = controller.TriAgentController(config.Config())
    res = asyncio.run(ctrl.run_screen_task("打开此电脑", live=True))
    assert res.ok and res.channel == "instant-uia" and res.meta["uia"] is True and res.meta["clicks"] == 2
    assert posted == [(57.0, 56.0, "left", 2)]
    search.assert_not_called()
