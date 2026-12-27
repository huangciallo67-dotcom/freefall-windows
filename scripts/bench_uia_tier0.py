"""Read-only A/B benchmark for Freefall v3.8 Windows UIA Tier 0 vs WinRT OCR.

Usage:
    python scripts/bench_uia_tier0.py --mode baseline|tier0 --window-tag <name> --runs 20 --out <json>

Never injects clicks, keys, or focus changes.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import statistics
import time
import tracemalloc
from contextlib import nullcontext
from ctypes import wintypes
from dataclasses import asdict
from pathlib import Path
from typing import Any

from freefall._win32 import ensure_dpi_aware
from freefall.capture.backends import make_backend
from freefall.capture.displays import list_displays
from freefall.capture.ocr_win import _run_winrt_pass, image_rect, warm_up_ocr
from freefall.capture.uia_tier0 import DropStats, Tier0Provider, _integrity_status, is_ocr_fallback_allowed


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((p / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _foreground_hwnd_and_rect() -> tuple[int, tuple[int, int, int, int] | None]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return 0, None
    rc = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
        return hwnd, None
    if rc.right <= rc.left or rc.bottom <= rc.top:
        return hwnd, None
    return hwnd, (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))


def _window_pid(hwnd: int) -> int:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        pid = wintypes.DWORD()
        ctypes.set_last_error(0)
        if user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid)):
            return pid.value
        if ctypes.get_last_error() == 5:
            raise PermissionError("Window access denied")
    except PermissionError:
        raise
    except (OSError, AttributeError):
        pass
    return 0


def _valid_rect(rect: tuple[float, float, float, float] | None) -> bool:
    return rect is not None and rect[2] > rect[0] and rect[3] > rect[1]


def _check_capture_gate(
    hwnd: int, win_rect: tuple[int, int, int, int] | None, pid: int | None = None,
) -> tuple[bool, str]:
    if hwnd <= 0 or not _valid_rect(win_rect):
        return False, "unknown_integrity"
    if pid is None:
        try:
            pid = _window_pid(hwnd)
        except PermissionError:
            return False, "blocked_integrity"
    if pid <= 0:
        return False, "unknown_integrity"
    integrity = _integrity_status(pid)
    if integrity == "allowed":
        return True, "allowed"
    return False, "blocked_integrity" if integrity == "blocked_integrity" else "unknown_integrity"


def _norm(text: str) -> str:
    return "".join(ch.lower() for ch in (text or "") if not ch.isspace())


def _measure_coord_delta(candidates, ocr_boxes, origin_x: float, origin_y: float, scale_x: float, scale_y: float) -> list[dict[str, Any]]:
    ocr_items = []
    for box in ocr_boxes:
        bx1, by1, bx2, by2 = box.bbox
        cx = origin_x + ((bx1 + bx2) / 2.0) * scale_x
        cy = origin_y + ((by1 + by2) / 2.0) * scale_y
        ocr_items.append((_norm(box.text), cx, cy))

    deltas: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cand in candidates:
        if cand.is_password or cand.is_offscreen or not cand.is_enabled:
            continue
        key = _norm(cand.name)
        if len(key) < 2 or key in seen:
            continue
        ux, uy = cand.rect.center
        matches = [it for it in ocr_items if it[0] == key]
        if not matches:
            continue
        _, ox, oy = min(matches, key=lambda it: math.hypot(ux - it[1], uy - it[2]))
        dx = round(ux - ox, 2)
        dy = round(uy - oy, 2)
        dist = round(math.hypot(dx, dy), 2)
        seen.add(key)
        deltas.append(
            {
                "name": cand.name,
                "uia_center": [ux, uy],
                "uia_rect": [cand.rect.left, cand.rect.top, cand.rect.right, cand.rect.bottom],
                "ocr_inside_uia_rect": bool(
                    cand.rect.left <= ox <= cand.rect.right and cand.rect.top <= oy <= cand.rect.bottom
                ),
                "ocr_center": [round(ox, 2), round(oy, 2)],
                "dx_px": dx,
                "dy_px": dy,
                "dist_px": dist,
            }
        )
        if len(deltas) >= 10:
            break
    return deltas


def _pick_display(displays, rect):
    cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    return next((d for d in displays if d.x <= cx < d.x + d.width_pt
                 and d.y <= cy < d.y + d.height_pt), displays[0])


def run_benchmark(mode: str, window_tag: str, runs: int) -> dict[str, Any]:
    ensure_dpi_aware()
    target_hwnd, initial_rect = _foreground_hwnd_and_rect()
    init_status = "allowed"
    try:
        initial_pid = _window_pid(target_hwnd) if target_hwnd > 0 else 0
    except PermissionError:
        initial_pid = 0
        init_status = "blocked_integrity"
    if init_status == "allowed" and (initial_pid <= 0 or not _valid_rect(initial_rect)):
        init_status = "unknown_integrity"
    displays = list_displays()
    records: list[dict[str, Any]] = []
    coord_deltas: list[dict[str, Any]] = []
    last_candidates = ()
    # The same warmed capture + WinRT path is timed for baseline and fallback.
    warm_up_ocr()
    cap = make_backend("auto")

    def live_target():
        if init_status != "allowed":
            return init_status, None
        live_hwnd, live_rect = _foreground_hwnd_and_rect()
        if live_hwnd <= 0:
            return "unknown_integrity", None
        if live_hwnd != target_hwnd:
            return "window_changed", None
        try:
            live_pid = _window_pid(live_hwnd)
        except PermissionError:
            return "blocked_integrity", None
        if live_pid <= 0:
            return "unknown_integrity", None
        if live_pid != initial_pid:
            return "window_changed", None
        # Check integrity for the very PID that passed the identity comparison.
        allowed, status = _check_capture_gate(live_hwnd, live_rect, live_pid)
        return status, live_rect if allowed else None

    def recognize():
        status, entry_rect = live_target()
        if entry_rect is None:
            return status, None
        live_disp = _pick_display(displays, entry_rect)
        live_edge = max(int(live_disp.width_pt), int(live_disp.height_pt), 1920)
        # Reject an off-display rectangle before capture, then map to the actual frame size.
        if not _valid_rect(image_rect(entry_rect, live_disp, (live_disp.width_pt, live_disp.height_pt))):
            return "unknown_integrity", None
        status, pre_rect = live_target()
        if pre_rect is None:
            return status, None
        if pre_rect != entry_rect:
            return "window_changed", None
        img = cap.grab(live_disp, live_edge)
        status, post_rect = live_target()
        if post_rect is None:
            return status, None
        if post_rect != entry_rect:
            return "window_changed", None
        focus = image_rect(entry_rect, live_disp, img.size)
        if not _valid_rect(focus):
            return "unknown_integrity", None
        return "allowed", (_run_winrt_pass(img.crop(focus)), focus, img.size, live_disp)

    tracemalloc.start()
    mem_before, _ = tracemalloc.get_traced_memory()
    capture_blocked = False
    try:
        with Tier0Provider() if mode == "tier0" else nullcontext() as provider:
            for _ in range(runs):
                start = time.perf_counter()
                status = "miss"
                snap = None
                if provider is not None:
                    status, rect = live_target()
                    if rect is not None:
                        snap = provider.snapshot(target_hwnd, budget_ms=400)
                        status = snap.status
                localized = bool(snap and snap.status == "ok" and snap.candidates and not snap.truncated)
                fallback = False
                ocr_count = 0
                if localized:
                    last_candidates = snap.candidates
                else:
                    if snap is not None:
                        fallback_status = "incomplete" if snap.status == "ok" else snap.status
                        fallback = is_ocr_fallback_allowed(fallback_status)
                        if not fallback:
                            last_candidates = ()
                    if provider is None or fallback:
                        gate_status, recognized = recognize()
                        if recognized is None:
                            status = gate_status
                            fallback = False
                            last_candidates = ()
                        else:
                            ocr_count = len(recognized[0])
                            if snap is None and ocr_count:
                                status = "ok"
                elapsed = round((time.perf_counter() - start) * 1000, 2)
                records.append({
                    "status": status,
                    "truncated": bool(snap and snap.truncated),
                    "fallback_used": fallback,
                    "e2e_ms": elapsed,
                    "uia_ms": round(snap.elapsed_ms, 2) if snap else 0.0,
                    "circuit_open_hit": bool(snap and snap.status == "circuit_open"),
                    "negative_cache_hit": bool(snap and snap.negative_cache_hit and snap.status != "circuit_open"),
                    "visited_nodes": snap.visited_nodes if snap else ocr_count,
                    "candidates": len(snap.candidates) if snap else ocr_count,
                    "ocr_boxes": ocr_count,
                    "hit": localized if snap else bool(ocr_count),
                    **asdict(snap.drop_stats if snap else DropStats()),
                })
                if status in {"window_changed", "blocked_integrity", "unknown_integrity"}:
                    capture_blocked = True
                    break
        _, mem_peak = tracemalloc.get_traced_memory()
        # Comparison pass is outside all timed runs.
        if not capture_blocked and last_candidates and initial_rect is not None:
            _, comparison = recognize()
            capture_blocked = comparison is None
            if comparison is not None:
                boxes, focus, size, disp = comparison
                sx, sy = disp.width_pt / max(1, size[0]), disp.height_pt / max(1, size[1])
                coord_deltas = _measure_coord_delta(
                    last_candidates, boxes, disp.x + focus[0] * sx, disp.y + focus[1] * sy, sx, sy,
                )
    finally:
        tracemalloc.stop()
        if getattr(cap, "supports_wgc_frame", False) is True:
            cap.close()

    metrics = ("truncated", "fallback_used", "e2e_ms", "uia_ms", "negative_cache_hit", "circuit_open_hit",
               "visited_nodes", "candidates", "ocr_boxes", "hit", *asdict(DropStats()))
    totals = {key: sum(record[key] for record in records) for key in metrics}
    averages = {key: round(total / max(1, len(records)), 4) for key, total in totals.items()}
    totals["negative_cache_hits"] = totals["negative_cache_hit"]
    totals["circuit_open_hits"] = totals["circuit_open_hit"]
    inside_count = sum(1 for delta in coord_deltas if delta["ocr_inside_uia_rect"])
    latencies_ms = [record["e2e_ms"] for record in records]
    return {
        "mode": mode,
        "window_tag": window_tag,
        "hwnd": target_hwnd,
        "window_rect": list(initial_rect) if initial_rect else None,
        "runs": runs,
        "completed_runs": len(records),
        "aborted": capture_blocked,
        "p50_ms": _percentile(latencies_ms, 50),
        "p95_ms": _percentile(latencies_ms, 95),
        "mean_ms": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0.0,
        "avg_visited_nodes": round(averages["visited_nodes"], 2),
        "avg_candidates": round(averages["candidates"], 2),
        "hit_rate": averages["hit"],
        "mem_delta_bytes": max(0, mem_peak - mem_before),
        "coord_deltas": coord_deltas,
        "ocr_inside_uia_rect_count": inside_count,
        "ocr_inside_uia_rect_rate": round(inside_count / len(coord_deltas), 4) if coord_deltas else 0.0,
        "circuit_open_hits": totals["circuit_open_hits"],
        "negative_cache_hits": totals["negative_cache_hits"],
        "latencies_ms": latencies_ms,
        "records": records,
        "totals": totals,
        "averages": averages,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freefall v3.8 UIA Tier 0 A/B benchmark (read-only)")
    parser.add_argument("--mode", choices=("baseline", "tier0"), required=True)
    parser.add_argument("--window-tag", required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    result = run_benchmark(args.mode, args.window_tag, max(1, args.runs))
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "latencies_ms"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
