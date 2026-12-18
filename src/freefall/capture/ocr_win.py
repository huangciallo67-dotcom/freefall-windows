"""Offline Windows OCR with a resident WinRT worker and RapidOCR fallback."""
from __future__ import annotations

import atexit
import difflib
import hashlib
import json
import re
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

from PIL import Image, ImageEnhance, ImageOps

_WORKER_PS = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($op, $resultType) {
    $method = $asTaskGeneric.MakeGenericMethod($resultType)
    $task = $method.Invoke($null, @($op))
    $task.Wait()
    return $task.Result
}

$engine = $null
$zh = [Windows.Globalization.Language]::new('zh-Hans-CN')
if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($zh)) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($zh)
}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $line = $line.Trim()
    if (-not $line) { continue }
    try {
        $req = $line | ConvertFrom-Json
        $path = [string]$req.path
        # ReadAllBytes closes the BMP before any async work can retain it.
        $memory = [System.IO.MemoryStream]::new([System.IO.File]::ReadAllBytes($path))
        $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($memory)
        try {
            $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            try {
                $ocr = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                $linesOut = @()
                foreach ($ol in $ocr.Lines) {
                    $wordsOut = @()
                    foreach ($w in $ol.Words) {
                        $r = $w.BoundingRect
                        $wordsOut += @{
                            t = $w.Text
                            x = [math]::Round($r.X, 1)
                            y = [math]::Round($r.Y, 1)
                            w = [math]::Round($r.Width, 1)
                            h = [math]::Round($r.Height, 1)
                        }
                    }
                    $linesOut += @{
                        text = $ol.Text
                        words = $wordsOut
                    }
                }
                $resp = @{ ok = $true; lines = $linesOut } | ConvertTo-Json -Compress -Depth 6
            } finally {
                $bitmap.Dispose()
            }
        } finally {
            $stream.Dispose()
            $memory.Dispose()
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
    }
    [Console]::Out.WriteLine($resp)
    [Console]::Out.Flush()
}
'''


Rect = tuple[int, int, int, int]


@dataclass(slots=True)
class OCRBox:
    text: str
    bbox: Rect
    confidence: float = 1.0
    tier: str = ""
    sub_spans: tuple[tuple[int, int, Rect], ...] = ()


@dataclass(frozen=True)
class OCRMatch:
    text: str
    matched_text: str
    score: float
    x: float  # center X in image pixels
    y: float  # center Y in image pixels
    width: float
    height: float
    match_type: str = "exact"
    tier: str = ""
    elapsed_ms: float = 0.0
    cache_hit: bool = False

    @property
    def center(self) -> tuple[int, int]:
        return round(self.x), round(self.y)

    @property
    def bbox(self) -> Rect:
        return (round(self.x - self.width / 2), round(self.y - self.height / 2),
                round(self.x + self.width / 2), round(self.y + self.height / 2))


CONFIRM_SINGLE_CHAR_WHITELIST = frozenset({"是", "否", "好"})


def stretch_image_contrast(img: Image.Image) -> Image.Image:
    """Stretch the last missed frame only. Flat channels are left unchanged."""
    return ImageOps.autocontrast(img, cutoff=1)


def compute_frame_hash(img: Image.Image | np.ndarray) -> str:
    if not isinstance(img, Image.Image):
        h, w = img.shape[:2]
        img = Image.fromarray(img[::max(1, h // 180), ::max(1, w // 320)])
    # Preserve RGB channels at 160x90 so subtle color/highlight/popup shifts invalidate cache.
    rgb = img.convert("RGB") if img.mode != "RGB" else img
    mini = rgb.resize((160, 90), Image.Resampling.BILINEAR)
    return hashlib.blake2b(mini.tobytes(), digest_size=16).hexdigest()


class OCRFrameCache:
    def __init__(self, ttl_s: float = 2.5, max_entries: int = 8):
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self._lock = threading.RLock()
        self._entries = OrderedDict()
        self._generation = 0

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def get(self, roi_key, tier, frame_hash) -> list[OCRBox] | None:
        key = (roi_key, tier, frame_hash)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires, boxes = entry
            if time.monotonic() >= expires:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return list(boxes)

    def put(self, roi_key, tier, frame_hash, boxes, *, generation=None) -> None:
        key = (roi_key, tier, frame_hash)
        with self._lock:
            if generation is not None and generation != self._generation:
                return  # A click cleared the cache while recognition was in flight.
            self._entries[key] = (time.monotonic() + self.ttl_s, tuple(boxes))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._entries.clear()


_OCR_CACHE = OCRFrameCache()


def clear_ocr_cache() -> None:
    _OCR_CACHE.clear()



def _normalize(text: str) -> str:
    return "".join(ch.lower() for ch in text if not ch.isspace() and ch not in "·•.,!?;:()[]{}《》「」『』\"'。！？，；：（）【】-_")


def _win_boxes(lines) -> list[OCRBox]:
    boxes = []
    for line in [lines] if isinstance(lines, dict) else lines:
        if not isinstance(line, dict):
            continue
        words = line.get("words") or []
        for word in [words] if isinstance(words, dict) else words:
            x, y = word.get("x", 0), word.get("y", 0)
            boxes.append(OCRBox(str(word.get("t") or ""), (
                round(x), round(y), round(x + word.get("w", 0)), round(y + word.get("h", 0)),
            )))
    return boxes


def _rapid_boxes(results) -> list[OCRBox]:
    boxes = []
    for item in results or []:
        if not item or len(item) < 2:
            continue
        xs, ys = zip(*item[0])
        boxes.append(OCRBox(str(item[1] or "").strip(),
                            (round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))),
                            float(item[2]) if len(item) > 2 else 1.0))
    return boxes


def _union(rects: list[Rect]) -> Rect:
    left, top, right, bottom = zip(*rects)
    return min(left), min(top), max(right), max(bottom)


def _neighbors(a: OCRBox, b: OCRBox) -> bool:
    x1, y1, x2, y2 = a.bbox
    u1, v1, u2, v2 = b.bbox
    ha, hb = max(1, y2 - y1), max(1, v2 - v1)
    if abs((y1 + y2 - v1 - v2) / 2) > 0.55 * min(ha, hb):
        return False
    height = (ha + hb) / 2
    na, nb = max(1, len(_normalize(a.text))), max(1, len(_normalize(b.text)))
    char_width = ((x2 - x1) / na + (u2 - u1) / nb) / 2
    # Conservative gap cap: stitches spaced game text ("作   战") without merging separate buttons ("[取消]   [确定]").
    return -0.4 * height <= u1 - x2 <= max(1.6 * char_width, 1.3 * height)


def stitch_wide_kerning_lines(boxes: list[OCRBox]) -> list[OCRBox]:
    """Return originals and contiguous horizontal runs with normalized word offsets."""
    rows: list[list[OCRBox]] = []
    for box in sorted(boxes, key=lambda b: b.bbox[0]):
        if box.sub_spans or not _normalize(box.text):
            continue
        neighbors = (row for row in rows if _neighbors(row[-1], box))
        closest = max(neighbors, key=lambda row: row[-1].bbox[2], default=None)
        if closest is None:
            rows.append([box])
        else:
            closest.append(box)
    candidates = list(boxes)
    for row in rows:
        if len(row) < 2:
            continue
        spans = []
        offset = 0
        for word in row:
            end = offset + len(_normalize(word.text))
            spans.append((offset, end, word.bbox))
            offset = end
        candidates.append(OCRBox("".join(w.text for w in row), _union([w.bbox for w in row]),
                                 min(w.confidence for w in row), row[0].tier, tuple(spans)))
    return candidates


def _substring_bbox(box: OCRBox, start: int, end: int, length: int) -> Rect:
    if box.sub_spans:
        parts = [rect for lo, hi, rect in box.sub_spans if lo < end and hi > start]
        if parts:
            return _union(parts)
    x, y, right, bottom = box.bbox
    unit = (right - x) / length
    return round(x + start * unit), y, round(x + end * unit), bottom


@lru_cache(maxsize=2048)
def _pinyin_keys(text: str) -> tuple[str, str]:
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        return "", ""
    syllables = lazy_pinyin(text)
    fuzzy = []
    for word in syllables:
        word = re.sub(r"^([zcs])h", r"\1", word)
        word = re.sub("^l", "n", word)
        fuzzy.append(re.sub(r"([iea]n)g$", r"\1", word))
    return "".join(syllables).lower(), "".join(fuzzy).lower()


def match_ocr_boxes(target: str, boxes: list[OCRBox], *, min_score: float = 0.72,
                    exclude_rect=None, allow_pinyin: bool = True, allow_stitch: bool = True,
                    tier: str = "", elapsed_ms: float = 0.0) -> OCRMatch | None:
    q = _normalize(target)
    if not q or not boxes:
        return None
    best = None

    def consider(box, rect, kind, score):
        nonlocal best
        if score < min_score or (best and score <= best.score):
            return
        x1, y1, x2, y2 = rect
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if exclude_rect:
            left, top, right, bottom = exclude_rect
            if left <= cx <= right and top <= cy <= bottom:
                return
        best = OCRMatch(target, box.text, round(score, 3), cx, cy, max(1, x2 - x1),
                        max(1, y2 - y1), kind, tier or box.tier, elapsed_ms)

    # Confirmation characters must occupy their own button, never a substring.
    if q in CONFIRM_SINGLE_CHAR_WHITELIST:
        for box in boxes:
            raw = box.text.strip()
            if len(raw) <= 4 and raw.strip("[]()（）【】").strip() == q:
                consider(box, box.bbox, "exact", 1.0)
        return best

    candidates = stitch_wide_kerning_lines(boxes) if allow_stitch else boxes
    for box in candidates:
        norm = _normalize(box.text)
        if norm == q:
            if box.sub_spans:
                consider(box, box.bbox, "stitched_exact", 0.95)
            else:
                consider(box, box.bbox, "exact", 1.0)
                if best and best.score == 1.0:
                    return best
        elif q in norm:
            start = norm.index(q)
            rect = _substring_bbox(box, start, start + len(q), len(norm))
            consider(box, rect, "substring", max(0.88, 0.96 - 0.02 * (len(norm) - len(q))))
    if best or len(q) < 2:
        return best

    py, fuzzy = _pinyin_keys(q) if allow_pinyin and re.search("[一-鿿]", q) else ("", "")
    for box in candidates:
        norm = _normalize(box.text)
        if not norm or abs(len(norm) - len(q)) > 2:
            continue
        if py:
            key, approx = _pinyin_keys(norm)
            if key == py:
                consider(box, box.bbox, "pinyin_exact", 0.93)
            elif approx == fuzzy:
                consider(box, box.bbox, "pinyin_fuzzy", 0.88)
            elif py in key:
                consider(box, box.bbox, "pinyin_exact", 0.89)
            elif (ratio := difflib.SequenceMatcher(None, py, key).ratio()) >= 0.84:
                consider(box, box.bbox, "pinyin_fuzzy", ratio * 0.90)
        ratio = difflib.SequenceMatcher(None, q, norm).ratio()
        consider(box, box.bbox, "fuzzy", min(0.87, ratio))
    return best


def _legacy_match(query, boxes, min_score, exclude_rect):
    # Legacy callers count exact multi-word labels as 1.0, even at min_score=1.
    q = _normalize(query)
    candidates = stitch_wide_kerning_lines(boxes)
    # The old WinRT parser also tested contiguous word spans within each line.
    for box in candidates[len(boxes):]:
        start = _normalize(box.text).find(q)
        end = start + len(q)
        spans = tuple((lo - start, hi - start, rect) for lo, hi, rect in box.sub_spans
                      if start <= lo and hi <= end)
        if len(spans) > 1 and spans[0][0] == 0 and spans[-1][1] == len(q):
            candidates.append(OCRBox(q, _union([r for _, _, r in spans]), sub_spans=spans))
    hit = match_ocr_boxes(query, candidates, min_score=min(min_score, 0.95),
                          exclude_rect=exclude_rect, allow_stitch=False)
    if hit and hit.match_type == "stitched_exact":
        hit = replace(hit, score=1.0)
    return hit if hit and hit.score >= min_score else None


def match_ocr_lines(
    lines: list[dict[str, Any]],
    query: str,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
) -> OCRMatch | None:
    return _legacy_match(query, _win_boxes(lines), min_score, exclude_rect)


def match_rapidocr_boxes(
    results: list[Any],
    query: str,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
) -> OCRMatch | None:
    return _legacy_match(query, _rapid_boxes(results), min_score, exclude_rect)


class _WindowsOCRWorker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._script_path: Path | None = None
        atexit.register(self.close)

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if self._script_path is None or not self._script_path.is_file():
            fd, name = tempfile.mkstemp(prefix="freefall_ocr_", suffix=".ps1")
            os.close(fd)
            self._script_path = Path(name)
            self._script_path.write_text(_WORKER_PS, encoding="utf-8-sig")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self._script_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creation_flags,
        )
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline()
        if '"ready":true' not in ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            self.close()
            raise RuntimeError(f"Windows OCR worker failed to start: {ready_line.strip()} {err.strip()}")
        return self._proc

    def recognize_file(self, image_path: Path) -> list[dict[str, Any]]:
        with self._lock:
            proc = self._ensure_started()
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({"path": str(image_path)}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            resp_line = proc.stdout.readline()
            if not resp_line:
                self.close()
                raise RuntimeError("Windows OCR worker exited unexpectedly")
            data = json.loads(resp_line)
            if not data.get("ok"):
                raise RuntimeError(str(data.get("error") or "OCR failed"))
            return data.get("lines") or []

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._script_path is not None:
            try:
                self._script_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._script_path = None


_WORKER = _WindowsOCRWorker()
_RAPID_LOCK = threading.Lock()
_RAPID_FAST = None
_RAPID_HI = None
_RAPID_UNAVAILABLE = False


def _get_rapid_ocr(high_res: bool = False):
    global _RAPID_FAST, _RAPID_HI, _RAPID_UNAVAILABLE
    if _RAPID_UNAVAILABLE:
        return None
    cached = _RAPID_HI if high_res else _RAPID_FAST
    if cached is not None:
        return cached
    with _RAPID_LOCK:
        cached = _RAPID_HI if high_res else _RAPID_FAST
        if cached is not None:
            return cached
        if _RAPID_UNAVAILABLE:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            threads = min(12, max(4, (os.cpu_count() or 8) // 2 or 4))
            engine = RapidOCR(
                use_cls=False,
                det_limit_side_len=1152 if high_res else 736,
                intra_op_num_threads=threads,
                rec_batch_num=6,
            )
            if high_res:
                _RAPID_HI = engine
            else:
                _RAPID_FAST = engine
            return engine
        except Exception:
            _RAPID_UNAVAILABLE = True
            return None


def warm_up_ocr() -> None:
    """Called on the application's background warm-up thread."""
    if sys.platform != "win32":
        return
    try:
        with _WORKER._lock:
            _WORKER._ensure_started()
    except Exception:
        pass
    _get_rapid_ocr(high_res=False)


def _run_winrt_pass(img: Image.Image) -> list[OCRBox]:
    fd, name = tempfile.mkstemp(prefix="ff_ocr_frame_", suffix=".bmp")
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            img.save(out, format="BMP")
        return _win_boxes(_WORKER.recognize_file(path))
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _run_rapid_pass(img: Image.Image, *, high_res: bool) -> list[OCRBox]:
    rapid = _get_rapid_ocr(high_res=high_res)
    if rapid is None:
        return []
    import numpy as np

    if high_res:
        img = ImageEnhance.Sharpness(ImageOps.autocontrast(img, cutoff=1)).enhance(1.6)
    results, _ = rapid(np.asarray(img), use_cls=False)
    return _rapid_boxes(results)


def _read_region(image: Image.Image, roi: Rect, tier: str, limit: int) -> list[OCRBox]:
    winrt = tier.startswith("winrt")
    scale = min(1.0, limit / max(1, max(image.size)))
    work = image
    if scale < 1:
        work = image.resize(tuple(max(1, round(n * scale)) for n in image.size), Image.Resampling.BILINEAR)
    if work.mode != "RGB":
        work = work.convert("RGB")
    boxes = _run_winrt_pass(work) if winrt else _run_rapid_pass(work, high_res=tier == "rapid_high")
    # Store original image coordinates, using the actual rounded width and height.
    sx, sy = image.width / work.width, image.height / work.height
    for box in boxes:
        x1, y1, x2, y2 = box.bbox
        box.bbox = (roi[0] + round(x1 * sx), roi[1] + round(y1 * sy),
                    roi[0] + round(x2 * sx), roi[1] + round(y2 * sy))
        box.tier = tier
    return boxes


def find_text_on_image(
    img: Image.Image,
    query: str,
    *,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
    focus_rect: tuple[float, float, float, float] | None = None,
    bypass_cache: bool = False,
) -> OCRMatch | None:
    """Exhaust the active window before searching the full frame."""
    if sys.platform != "win32" or not _normalize(query):
        return None
    started = time.perf_counter()
    full = (0, 0, img.width, img.height)
    focus = full
    if focus_rect is not None:
        x1, y1, x2, y2 = map(round, focus_rect)
        rect = max(0, x1), max(0, y1), min(img.width, x2), min(img.height, y2)
        if rect[2] > rect[0] and rect[3] > rect[1]:
            focus = rect

    passes = []
    if focus != full:
        passes.extend([("winrt_roi", focus, 1600), ("rapid_fast", focus, 1024),
                       ("rapid_high", focus, 1600)])
    passes.extend([("winrt_full", full, 1600), ("rapid_fast", full, 1280),
                   ("rapid_high", full, 1600)])
    generation = _OCR_CACHE.generation
    regions = {}
    for tier, roi, limit in passes:
        if roi not in regions:
            region = img if roi == full else img.crop(roi)
            regions[roi] = region, compute_frame_hash(region)
        region, digest = regions[roi]
        # Isolate even empty full-screen passes by focus and exclusion.
        key = (roi, focus_rect, exclude_rect)
        boxes = None if bypass_cache else _OCR_CACHE.get(key, tier, digest)
        cached = boxes is not None
        if not cached:
            try:
                boxes = _read_region(region, roi, tier, limit)
            except Exception:
                continue  # A missing language pack or runtime need not disable other tiers.
            _OCR_CACHE.put(key, tier, digest, boxes, generation=generation)
        hit = match_ocr_boxes(query, boxes, min_score=min_score, exclude_rect=exclude_rect, tier=tier)
        if hit:
            return replace(hit, elapsed_ms=(time.perf_counter() - started) * 1000, cache_hit=cached)
    return None
