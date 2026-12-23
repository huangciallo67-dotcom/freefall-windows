"""Offline Windows OCR with a resident WinRT worker and RapidOCR fallback."""
from __future__ import annotations

import atexit
import difflib
import hashlib
import json
import logging
import re
import os
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict
from importlib.util import find_spec
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

from PIL import Image, ImageEnhance, ImageOps

from . import winrt_ocr_native
from .frame_diff import FrameDiffDetector, compute_thumbnail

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


@dataclass(frozen=True)
class OCRResult:
    status: str
    match: OCRMatch | None = None
    readable: bool = False


class _Ambiguous(Exception):
    pass


_STATE = threading.RLock()
_IDLE = threading.Condition(_STATE)
SINGLE_CHAR_WHITELIST = CONFIRM_SINGLE_CHAR_WHITELIST = frozenset({"是", "否", "好"})


def stretch_image_contrast(img: Image.Image) -> Image.Image:
    """Stretch the last missed frame only. Flat channels are left unchanged."""
    return ImageOps.autocontrast(img, cutoff=1)


def compute_frame_hash(img: Image.Image | np.ndarray) -> str:
    if not isinstance(img, Image.Image):
        h, w = img.shape[:2]
        img = Image.fromarray(img[::max(1, h // 180), ::max(1, w // 320)])
    # Preserve RGB channels at 160x90 so subtle color/highlight/popup shifts invalidate cache.
    return _thumbnail_hash(compute_thumbnail(img))


def _thumbnail_hash(thumb: Image.Image) -> str:
    return hashlib.blake2b(thumb.tobytes(), digest_size=16).hexdigest()


class OCRFrameCache:
    def __init__(self, ttl_s: float = 2.5, max_entries: int = 8):
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self._lock = _STATE
        self._entries = OrderedDict()
        self._generation = 0
        self._diff = FrameDiffDetector(ttl_s, max_entries, lock=self._lock)

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def get(self, roi_key, tier, frame_hash, thumb: Image.Image | None = None,
            frame_size: tuple[int, int] | None = None) -> list[OCRBox] | None:
        if thumb is not None:
            return self._diff.get((roi_key, tier, frame_size), frame_hash, thumb, now=time.monotonic())[0]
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

    def put(self, roi_key, tier, frame_hash, boxes, *, generation=None, thumb: Image.Image | None = None,
            frame_size: tuple[int, int] | None = None) -> None:
        key = (roi_key, tier, frame_hash)
        with self._lock:
            if generation is not None and generation != self._generation:
                return  # A click cleared the cache while recognition was in flight.
            now = time.monotonic()
            if thumb is not None:
                self._diff.put((roi_key, tier, frame_size), frame_hash, thumb, boxes,
                               now=now, generation=generation)
            self._entries[key] = (now + self.ttl_s, tuple(boxes))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._entries.clear()
            self._diff.invalidate()


_OCR_CACHE = OCRFrameCache()
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Prefetch:
    hwnd: int
    timestamp: float
    ttl_s: float
    display: Any
    rect: Rect
    size: tuple[int, int]
    focus: Rect
    ocr_result: tuple[OCRBox, ...]


_prefetched: _Prefetch | None = None
_prefetch_thread: threading.Thread | None = None
_prefetch_token: threading.Event | None = None
_prefetch_epoch = 0


def cancel_prefetch() -> None:
    global _prefetched, _prefetch_epoch
    with _STATE:
        _prefetch_epoch += 1
        _prefetched = None
        if _prefetch_token is not None:
            _prefetch_token.set()  # Wake the owner, never join a native call on Esc.


def invalidate_cache(hwnd=None, reason="click") -> None:
    # Even a local click can change a full-screen fallback in another window.
    with _STATE:
        cancel_prefetch()
        _OCR_CACHE.clear()
    try:
        from .desktop_uia import invalidate_desktop_icon_cache

        invalidate_desktop_icon_cache()
    except Exception:
        pass


def clear_ocr_cache() -> None:
    invalidate_cache()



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


def _rapid_boxes(
    results,
    *,
    sx: float = 1.0,
    sy: float = 1.0,
    bounds: tuple[int, int] | None = None,
) -> list[OCRBox]:
    boxes = []
    for item in results or []:
        if not item or len(item) < 2:
            continue
        xs, ys = zip(*item[0])
        x1, y1 = round(min(xs) * sx), round(min(ys) * sy)
        x2, y2 = round(max(xs) * sx), round(max(ys) * sy)
        if bounds is not None:
            bw, bh = bounds
            x1 = max(0, min(bw, x1))
            y1 = max(0, min(bh, y1))
            x2 = max(x1, min(bw, x2))
            y2 = max(y1, min(bh, y2))
            if x2 <= x1 or y2 <= y1:
                continue
        boxes.append(OCRBox(str(item[1] or "").strip(), (x1, y1, x2, y2),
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


def _horizontal_rows(boxes, *, literal_target=None):
    rows: list[list[OCRBox]] = []
    for box in sorted(boxes, key=lambda b: b.bbox[0]):
        if literal_target is None and (box.sub_spans or not _normalize(box.text)):
            continue
        neighbors = (row for row in rows if _neighbors(row[-1], box))
        closest = max(neighbors, key=lambda row: row[-1].bbox[2], default=None)
        if (closest and literal_target and
                "".join(closest[-1].text.split()).casefold() == literal_target == "".join(box.text.split()).casefold()):
            # Already complete adjacent names must remain two independent candidates.
            closest = None
        if closest is None:
            rows.append([box])
        else:
            closest.append(box)
    return rows


def stitch_wide_kerning_lines(boxes: list[OCRBox]) -> list[OCRBox]:
    """Return originals and contiguous horizontal runs with normalized word offsets."""
    candidates = list(boxes)
    for row in _horizontal_rows(boxes):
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


_DETAILS = re.compile(
    r"(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:(?:上午|下午)?\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)?)?"
    r"(?:文件夹|文件|filefolder|folder)?", re.I)


def _strip_folder_icon(row):
    """Drop one icon, never a whole word or an arbitrary leading ideograph."""
    first = row[0]
    text = first.text
    if not text:
        return row
    x, y, r, b = first.sub_spans[0][2] if first.sub_spans else first.bbox
    # At native resolution WinRT sometimes reads the flat folder glyph as 亠.
    flat_icon = (text[0] == "亠" and (len(text) == 1 or first.sub_spans)
                 and r - x >= 1.6 * (b - y))
    if text[0] not in "0OoＯ０□▢☐○◯" and not flat_icon:
        return row
    if len(text) == 1:
        return row[1:]
    if first.sub_spans and first.sub_spans[0][1] != 1:
        return row  # No separate icon bounds.
    bounds = _substring_bbox(first, 1, len(text), len(text))
    return [replace(first, text=text[1:], bbox=bounds, sub_spans=()), *row[1:]]


def _one_cjk_error(target, actual):
    if not re.fullmatch(r"[\u3400-\u9fff]{4,}", target) or not re.fullmatch(r"[\u3400-\u9fff]+", actual):
        return False
    if len(actual) == len(target):
        return sum(a != b for a, b in zip(actual, target)) == 1
    if len(actual) == len(target) - 1:
        return any(target[:i] + target[i + 1:] == actual for i in range(len(target)))
    return False


def explorer_label_boxes(boxes, goal: str, *, allow_fuzzy=False) -> list[OCRBox]:
    """One candidate per contiguous row. Preserve punctuation and reject filename prefixes."""
    target = "".join(goal.split()).casefold()
    if not target:
        return []
    matches, weak = [], []
    suffix_conflict = False
    for row in _horizontal_rows(boxes, literal_target=target):
        if "\u3400" <= target[0] <= "\u9fff":
            row = _strip_folder_icon(row)
        if not row:
            continue
        text = ""
        spans = []
        for i, word in enumerate(row):
            if i:
                gap = word.bbox[0] - row[i - 1].bbox[2]
                # WinRT omits whitespace between words. A visible gap can mark a column.
                if gap >= max(2, (word.bbox[3] - word.bbox[1]) * 0.22):
                    text += " "
            spans.append((len(text), word))
            text += word.text
        compact = "".join(text.split()).casefold()
        if compact == target:
            bounds = _union([word.bbox for word in row])
        elif compact.startswith(target):
            if not _DETAILS.fullmatch(unicodedata.normalize("NFKC", compact[len(target):])):
                suffix_conflict = True
                continue
            # WinRT can mix ASCII and full-width slashes within a single date.
            # Only a separated date/type may follow the name. Never click the date column.
            prefix = re.match(r"\s*" + r"\s*".join(map(re.escape, target)) + r"(?=\s)", text, re.I)
            if not prefix:
                suffix_conflict = True
                continue
            parts = []
            for start, word in spans:
                n = prefix.end() - start
                if n <= 0:
                    break
                if n >= len(word.text):
                    parts.append(word.bbox)
                else:
                    parts.append(_substring_bbox(word, 0, n, len(word.text)))
            bounds = _union(parts)
        elif allow_fuzzy and _one_cjk_error(target, compact):
            weak.append(OCRBox(text, _union([b.bbox for b in row]), min(b.confidence for b in row), row[0].tier))
            continue
        else:
            continue
        matches.append(OCRBox(goal, bounds, min(b.confidence for b in row), row[0].tier))
    # Never let pane preference make an ambiguous fuzzy match look unique.
    return matches or (weak if len(weak) == 1 and not suffix_conflict else [])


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
                    tier: str = "", elapsed_ms: float = 0.0, strict: bool = False, focus=None) -> OCRMatch | None:
    q = _normalize(target)
    if not q or not boxes:
        return None
    best = None
    rank = (-1.0, False)
    tied = False

    def resolve():
        if tied and strict:
            raise _Ambiguous
        return None if tied else best

    def consider(box, rect, kind, score):
        nonlocal best, rank, tied
        if score < min_score:
            return
        x1, y1, x2, y2 = rect
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if exclude_rect:
            left, top, right, bottom = exclude_rect
            if left <= cx <= right and top <= cy <= bottom:
                return
        inside = bool(focus and focus[0] <= cx < focus[2] and focus[1] <= cy < focus[3])
        current = (round(score, 3), inside)
        if current == rank and best:
            tied |= best.center != (round(cx), round(cy))
            return
        if current < rank:
            return
        rank, tied = current, False
        best = OCRMatch(target, box.text, round(score, 3), cx, cy, max(1, x2 - x1),
                        max(1, y2 - y1), kind, tier or box.tier, elapsed_ms)

    # Confirmation characters must occupy their own button, never a substring.
    if len(q) == 1:
        for box in boxes:
            raw = box.text.strip()
            if raw == q or (q in CONFIRM_SINGLE_CHAR_WHITELIST and
                            raw in (f"[{q}]", f"({q})", f"（{q}）", f"【{q}】")):
                consider(box, box.bbox, "exact", 1.0)
        return resolve()

    candidates = stitch_wide_kerning_lines(boxes) if allow_stitch else boxes
    for box in candidates:
        norm = _normalize(box.text)
        if norm == q:
            if box.sub_spans:
                consider(box, box.bbox, "stitched_exact", 0.95)
            else:
                consider(box, box.bbox, "exact", 1.0)
        elif q in norm:
            for occurrence in re.finditer(re.escape(q), norm):
                rect = _substring_bbox(box, occurrence.start(), occurrence.end(), len(norm))
                consider(box, rect, "substring", max(0.88, 0.96 - 0.02 * (len(norm) - len(q))))
    if best or len(q) < 2:
        return resolve()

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
    return resolve()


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
        self._proc: subprocess.Popen[str] | None = None
        self._script_path: Path | None = None

    def _ensure_started(self) -> subprocess.Popen[str]:
        with _STATE:
            if self is not _worker():
                raise TimeoutError
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            script = self._script_path
        if script is None or not script.is_file():
            fd, name = tempfile.mkstemp(prefix="freefall_ocr_", suffix=".ps1")
            script = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8-sig") as out:
                    out.write(_WORKER_PS)
                with _STATE:
                    if self is not _worker():
                        raise TimeoutError
                    self._script_path = script
            except Exception:
                script.unlink(missing_ok=True)
                raise
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creation_flags,
        )
        with _STATE:
            if self is not _WORKER or _JOB.token is not _ACTIVE:
                proc.kill()
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
                raise TimeoutError
            self._proc = proc
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        if '"ready":true' not in ready_line:
            self.close()
            raise RuntimeError(f"Windows OCR worker failed to start: {ready_line.strip()}")
        return proc

    def recognize_file(self, image_path: Path) -> list[dict[str, Any]]:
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
        with _STATE:
            proc, self._proc = self._proc, None
            script, self._script_path = self._script_path, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                # Reap after kill too: without wait() the process handle
                # lingers until GC, which is exactly the accumulation
                # P0-3 is about.
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
        if script is not None:
            try:
                script.unlink(missing_ok=True)
            except OSError:
                pass


_WORKER = _WindowsOCRWorker()
_RAPID_FAST = _RAPID_HI = None
_RAPID_UNAVAILABLE = False
_ACTIVE = None
_JOB = threading.local()

# Circuit breaker for zombie OCR threads (P0-3). A native call that outlives
# its deadline cannot be interrupted, so every retry used to spawn another
# daemon thread (and PowerShell child) that might never exit. After
# _TIMEOUT_LIMIT consecutive such overruns _bounded stops starting new work
# for a cooldown, then lets a single probe through: success closes the
# breaker, another overrun re-opens it. reset_ocr_timeout_streak() is the
# manual/doctor recovery entry point, so OCR is never bricked permanently.
# A second, harder cap bounds *live* zombies: if the native engine is fully
# deadlocked, every cooldown probe would otherwise leak one more immortal
# daemon thread per minute. _live_zombies counts threads still running past
# their deadline; a slot is reclaimed only when that thread truly exits, so
# at _LIVE_ZOMBIE_LIMIT _bounded fails fast (no new thread, no probe) until
# a zombie actually returns. 5 = the 3-strike breaker allowance plus two
# cooldown probes: generous for a transient stall, bounded for a deadlock.
_TIMEOUT_LIMIT = 3
_TIMEOUT_COOLDOWN_S = 60.0
_LIVE_ZOMBIE_LIMIT = 5
_timeout_streak = 0
_circuit_open_until = 0.0
_live_zombies = 0


def ocr_timeout_status() -> dict[str, Any]:
    """Snapshot for doctor/status reporting; safe to call from any thread."""
    with _STATE:
        return dict(timeout_streak=_timeout_streak,
                    timeout_limit=_TIMEOUT_LIMIT,
                    live_zombies=_live_zombies,
                    live_zombie_limit=_LIVE_ZOMBIE_LIMIT,
                    ocr_disabled=(_timeout_streak >= _TIMEOUT_LIMIT
                                  and time.monotonic() < _circuit_open_until)
                    or _live_zombies >= _LIVE_ZOMBIE_LIMIT)


def reset_ocr_timeout_streak() -> None:
    """Clear the timeout circuit breaker (doctor / user-initiated retry).

    Deliberately does NOT touch _live_zombies: resetting must not pretend
    still-running zombie threads have exited. Their slots are reclaimed
    only when each thread's run() actually finishes.
    """
    global _timeout_streak, _circuit_open_until
    with _STATE:
        _timeout_streak = 0
        _circuit_open_until = 0.0


def _note_ocr_overrun_locked() -> None:
    """Record a still-running native call past its deadline. _STATE held."""
    global _timeout_streak, _circuit_open_until
    _timeout_streak += 1
    if _timeout_streak >= _TIMEOUT_LIMIT:
        _circuit_open_until = time.monotonic() + _TIMEOUT_COOLDOWN_S
        _LOG.warning(
            "OCR timed out %d times in a row; circuit open for %.0fs "
            "(zombie-thread guard)", _timeout_streak, _TIMEOUT_COOLDOWN_S)


def _note_ocr_finished_locked() -> None:
    """A job's thread actually ended, so the engine is responsive. _STATE held."""
    global _timeout_streak, _circuit_open_until
    _timeout_streak = 0
    _circuit_open_until = 0.0


def _worker():
    with _STATE:
        if _ACTIVE is None or getattr(_JOB, "token", None) is not _ACTIVE:
            raise TimeoutError
        return _WORKER


@atexit.register
def _shutdown():
    cancel_prefetch()
    with _STATE:
        pending = _prefetch_thread
    if pending and pending.is_alive():
        pending.join(timeout=0.25)
    with _STATE:
        worker = _WORKER
    worker.close()


def _bounded(fn, timeout_s, *, prefetch_epoch=None):
    """One owner per engine. Never hold the state lock over native calls or pipe I/O."""
    global _ACTIVE, _WORKER, _RAPID_FAST, _RAPID_HI, _RAPID_UNAVAILABLE
    global _prefetch_token, _live_zombies
    deadline = time.monotonic() + timeout_s
    token = threading.Event()
    # token doubles as the prefetch-cancel wakeup (cancel_prefetch sets it
    # while the native call may still be running), so completion needs its
    # own event: done is set only by run() actually exiting.
    done = threading.Event()
    # Per-job zombie accounting flag, only touched under _STATE: set when
    # this job's thread is counted in _live_zombies, cleared (with the
    # decrement) by run()'s finally when the thread truly exits.
    counted_as_zombie = [False]

    def _guard_closed_locked() -> bool:
        # Circuit open or live-zombie cap reached: fail fast instead of
        # piling up another uninterruptible native thread. After the
        # cooldown the next call is the probe that can close the breaker
        # again -- unless the zombie cap is hit, in which case even the
        # probe waits until a zombie thread actually exits.
        return (_live_zombies >= _LIVE_ZOMBIE_LIMIT
                or (_timeout_streak >= _TIMEOUT_LIMIT
                    and time.monotonic() < _circuit_open_until))

    with _IDLE:
        if _guard_closed_locked():
            return OCRResult("timeout")
        if prefetch_epoch is not None:
            if _ACTIVE is not None or prefetch_epoch != _prefetch_epoch:
                return OCRResult("timeout")
        elif _prefetch_token is not None:
            # Live OCR has priority over speculative work.
            cancel_prefetch()
        if not _IDLE.wait_for(lambda: _ACTIVE is None, timeout=max(0, timeout_s)):
            return OCRResult("timeout")
        # Recheck after waiting: the job we queued behind may have tripped
        # the breaker or filled the zombie cap while we waited, and queued
        # waiters must not each start a thread past the cap in turn.
        if _guard_closed_locked():
            return OCRResult("timeout")
        if time.monotonic() >= deadline:
            return OCRResult("timeout")
        _ACTIVE = token
        if prefetch_epoch is not None:
            _prefetch_token = token
        generation = _OCR_CACHE.generation

    result = OCRResult("timeout")

    def run():
        nonlocal result
        global _live_zombies
        _JOB.token = token
        try:
            result = fn()
        except _Ambiguous:
            result = OCRResult("ambiguous")
        except TimeoutError:
            pass
        except BaseException as exc:
            result = exc
        finally:
            # Reclaim the zombie slot (if counted) and publish completion
            # atomically under _STATE: the caller decides "still running"
            # by checking done under the same lock, so a thread finishing
            # right at the deadline is either counted-then-reclaimed here
            # or seen as finished there -- never counted and leaked.
            with _STATE:
                if counted_as_zombie[0]:
                    counted_as_zombie[0] = False
                    _live_zombies = max(0, _live_zombies - 1)
                done.set()
                token.set()

    try:
        threading.Thread(target=run, daemon=True, name="ocr-pass").start()
    except RuntimeError:
        with _STATE:
            _prefetch_token = None
            _ACTIVE = None
            _IDLE.notify_all()
        return OCRResult("timeout")
    finished = token.wait(max(0, deadline - time.monotonic()))
    with _STATE:
        _prefetch_token = None
        _ACTIVE = None
        _IDLE.notify_all()
        # Only a thread still running past its deadline is a zombie risk;
        # a job that finished (even with a timeout/exception result) proves
        # the engine responds, so it clears the streak instead. done is
        # set under _STATE by run(), so rechecking it here (lock held)
        # distinguishes "still running" from "finished just past deadline":
        # the latter counts toward the streak but takes no zombie slot.
        # finished can also mean prefetch-cancel woke us while the native
        # call still runs: that thread is abandoned-but-live, so it takes
        # a zombie slot without counting as a deadline overrun.
        still_running = not done.is_set()
        if finished and not still_running:
            _note_ocr_finished_locked()
        elif not finished:
            _note_ocr_overrun_locked()
        if still_running and not counted_as_zombie[0]:
            counted_as_zombie[0] = True
            _live_zombies += 1
            if _live_zombies >= _LIVE_ZOMBIE_LIMIT:
                _LOG.warning(
                    "OCR live zombie threads at cap %d; failing fast "
                    "until one exits", _LIVE_ZOMBIE_LIMIT)
        if not finished or (isinstance(result, OCRResult) and result.status == "timeout"):
            winrt_ocr_native.reset_native_ocr()
        if prefetch_epoch is not None and (not finished or prefetch_epoch != _prefetch_epoch
                                           or isinstance(result, OCRResult)):
            # Detach the interrupted pipe before another job can read its response.
            old, _WORKER = _WORKER, _WindowsOCRWorker()
            threading.Thread(target=old.close, daemon=True).start()
            return OCRResult("timeout")
        if not finished or (isinstance(result, OCRResult) and result.status == "timeout"):
            old, _WORKER = _WORKER, _WindowsOCRWorker()
            _RAPID_FAST = _RAPID_HI = None
            _RAPID_UNAVAILABLE = False
            invalidate_cache(reason="timeout")
            threading.Thread(target=old.close, daemon=True).start()
            return OCRResult("timeout")
        if generation != _OCR_CACHE.generation:
            return OCRResult("timeout")
    if isinstance(result, BaseException):
        raise result
    return result


def _get_rapid_ocr(high_res: bool = False):
    global _RAPID_FAST, _RAPID_HI, _RAPID_UNAVAILABLE
    with _STATE:
        owner = _worker()  # _bounded grants this job exclusive initialization.
        generation = _OCR_CACHE.generation
        cached = _RAPID_HI if high_res else _RAPID_FAST
        if cached is not None or _RAPID_UNAVAILABLE:
            return cached
    try:
        from rapidocr_onnxruntime import RapidOCR
        engine = RapidOCR(
            use_cls=False, det_limit_side_len=960 if high_res else 736,
            intra_op_num_threads=min(12, max(4, (os.cpu_count() or 8) // 2)), rec_batch_num=6,
        )
    except Exception:
        with _STATE:
            if owner is _WORKER and generation == _OCR_CACHE.generation:
                _RAPID_UNAVAILABLE = True
        return None
    with _STATE:
        if owner is not _WORKER or generation != _OCR_CACHE.generation:
            raise TimeoutError
        if high_res:
            _RAPID_HI = engine
        else:
            _RAPID_FAST = engine
    return engine


def warm_up_ocr() -> None:
    def warm():
        try:
            if winrt_ocr_native.is_native_winrt_ocr_available():
                winrt_ocr_native.warm_up_native_ocr()
            else:
                _worker()._ensure_started()
        except Exception:
            pass
        _get_rapid_ocr()
        return OCRResult("empty")

    if sys.platform == "win32":
        _bounded(warm, 8.0)


_NATIVE_WARNED = False


def ocr_engine_status() -> dict[str, Any]:
    status = winrt_ocr_native.native_ocr_status()
    try:
        rapid = find_spec("rapidocr_onnxruntime") is not None
    except (ImportError, ValueError):
        rapid = False
    return dict(native=status["available"], mode=status["mode"], fallback="PowerShell WinRT",
                rapidocr=not _RAPID_UNAVAILABLE and rapid,
                diff_cache=_OCR_CACHE._diff.stats(),
                **ocr_timeout_status())


def _run_winrt_pass(img: Image.Image | Any) -> list[OCRBox]:
    global _NATIVE_WARNED
    reason = "disabled or unavailable"
    if winrt_ocr_native.is_native_winrt_ocr_available():
        try:
            return _win_boxes(winrt_ocr_native.recognize_frame_or_image(img))
        except TimeoutError:
            raise
        except Exception as exc:
            reason = str(exc)
    with _STATE:
        if not _NATIVE_WARNED:
            _LOG.warning("Native WinRT OCR %s, using PowerShell fallback", reason)
            _NATIVE_WARNED = True
    if not isinstance(img, Image.Image):
        try:
            img = img.to_pil() if hasattr(img, "to_pil") else img.image
        except Exception as exc:
            _LOG.warning("WGC frame unavailable for PowerShell fallback: %s", exc)
            return []
    fd, name = tempfile.mkstemp(prefix="ff_ocr_frame_", suffix=".bmp")
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            img.save(out, format="BMP")
        return _win_boxes(_worker().recognize_file(path))
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


# Downscale >1600px frames to 1280px for crisp CRNN crops while DBNet det_limit_side_len (736/960) stays <=600ms.
RAPID_HIRES_THRESHOLD = 1600
RAPID_MAX_SIDE = 1280


def _run_rapid_pass(img: Image.Image, *, high_res: bool) -> list[OCRBox]:
    rapid = _get_rapid_ocr(high_res=high_res)
    if rapid is None:
        return []
    import numpy as np

    orig_w, orig_h = img.size
    longest = max(orig_w, orig_h)
    work = img
    if longest > RAPID_HIRES_THRESHOLD:
        scale = RAPID_MAX_SIDE / longest
        work = img.resize(
            (max(1, round(orig_w * scale)), max(1, round(orig_h * scale))),
            Image.Resampling.BILINEAR,
        )
    if work.mode != "RGB":
        work = work.convert("RGB")
    if high_res:
        work = ImageEnhance.Sharpness(ImageOps.autocontrast(work, cutoff=1)).enhance(1.6)
    results, _ = rapid(np.asarray(work), use_cls=False)
    if work.size != (orig_w, orig_h):
        return _rapid_boxes(
            results,
            sx=orig_w / max(1, work.width),
            sy=orig_h / max(1, work.height),
            bounds=(orig_w, orig_h),
        )
    return _rapid_boxes(results)


def _read_region(image: Image.Image, roi: Rect, tier: str, limit: int) -> list[OCRBox]:
    winrt = tier.startswith("winrt")
    scale = min(1.0, limit / max(1, max(image.size)))
    work = image
    if scale < 1:
        work = image.resize(tuple(max(1, round(n * scale)) for n in image.size), Image.Resampling.BILINEAR)
    if work.mode != "RGB":
        work = work.convert("RGB")
    if winrt and scale == 1 and work is not image and getattr(image, "_wgc_bitmap", None) is not None:
        setattr(work, "_wgc_bitmap", image._wgc_bitmap)
        if getattr(image, "_wgc_frame", None) is not None:
            setattr(work, "_wgc_frame", image._wgc_frame)
    boxes = _run_winrt_pass(work) if winrt else _run_rapid_pass(work, high_res=tier == "rapid_high")
    # Store original image coordinates, using the actual rounded width and height.
    sx, sy = image.width / work.width, image.height / work.height
    for box in boxes:
        x1, y1, x2, y2 = box.bbox
        box.bbox = (roi[0] + round(x1 * sx), roi[1] + round(y1 * sy),
                    roi[0] + round(x2 * sx), roi[1] + round(y2 * sy))
        box.tier = tier
    return boxes


def image_rect(rect, display, size):
    if rect is None:
        return None
    width, height = float(size[0]), float(size[1])
    if width <= 0 or height <= 0:
        return None
    sx = width / max(1.0, display.width_pt)
    sy = height / max(1.0, display.height_pt)
    x1, y1, x2, y2 = rect
    cx1 = max(0.0, min(width, (x1 - display.x) * sx))
    cy1 = max(0.0, min(height, (y1 - display.y) * sy))
    cx2 = max(0.0, min(width, (x2 - display.x) * sx))
    cy2 = max(0.0, min(height, (y2 - display.y) * sy))
    if cx2 <= cx1 or cy2 <= cy1:
        return None
    return (cx1, cy1, cx2, cy2)


def _foreground():
    from ctypes import byref, c_void_p, wintypes
    from .._win32 import (
        _window_api, get_active_target_window_rect, inspect_foreground_window, inspect_ocr_target,
    )

    info = inspect_foreground_window()
    if getattr(info, "blocked_reason", None) == "self_process" or getattr(info, "pid", None) == os.getpid():
        target = inspect_ocr_target()
        if not target:
            return None
        under, rect = target
        if not under.hwnd or not under.safe or under.uipi_blocked:
            return None
        return getattr(under, "root_hwnd", None) or under.hwnd, rect
    if not info.hwnd or not info.safe or info.uipi_blocked:
        return None
    api = _window_api()
    actual = wintypes.RECT()
    root = getattr(info, "root_hwnd", None) or info.hwnd
    if api.IsIconic(c_void_p(root)) or not api.GetWindowRect(root, byref(actual)):
        return None
    # The live helper can fall back to another visible window. Don't cache that
    # window's pixels under the foreground handle.
    rect = get_active_target_window_rect()
    if rect == (actual.left, actual.top, actual.right, actual.bottom):
        return root, rect
    return None


EXPLORER_WINRT_LIMIT = 2560
RAPID_MIN_BUDGET_S = 0.35


def _window_winrt_limit(hwnd):
    from .._win32 import _class_name, _window_api

    if sys.platform == "win32" and hwnd and _class_name(_window_api(), hwnd) in {"CabinetWClass", "ExploreWClass"}:
        return EXPLORER_WINRT_LIMIT
    return 1600


def _capture_prefetch(epoch, ttl_s):
    from .backends import MSSBackend, make_backend
    from .displays import pick_display

    target = _foreground()
    if not target or epoch != _prefetch_epoch:
        _LOG.debug("OCR prefetch skipped: unavailable foreground or cancelled")
        return None
    hwnd, rect = target
    display = pick_display(0)
    timestamp = time.monotonic()
    backend = make_backend("auto")
    try:
        img = backend.grab(display, max(int(display.width_pt), int(display.height_pt), 1920))
    finally:
        if getattr(backend, "supports_wgc_frame", False) is True:
            backend.close()
        MSSBackend.close_current_thread_handle()
    if epoch != _prefetch_epoch or target != _foreground():
        return None
    mapped = image_rect(rect, display, img.size)
    if mapped is None:
        return None
    x1, y1, x2, y2 = map(round, mapped)
    focus = max(0, min(img.width, x1)), max(0, min(img.height, y1)), max(0, min(img.width, x2)), max(0, min(img.height, y2))
    if focus[2] <= focus[0] or focus[3] <= focus[1]:
        return None
    full = focus == (0, 0, img.width, img.height)
    region = img if full else img.crop(focus)
    tier = "winrt_full" if full else "winrt_roi"
    limit = _window_winrt_limit(hwnd)
    boxes = _bounded(lambda: _read_region(region, focus, tier, limit),
                     min(2.5, ttl_s), prefetch_epoch=epoch)
    if isinstance(boxes, OCRResult) or not boxes:
        _LOG.debug("OCR prefetch empty, busy or interrupted")
        return None
    return _Prefetch(hwnd, timestamp, ttl_s, display, rect, img.size, focus, tuple(boxes))


def prefetch_active_window_ocr(ttl_s: float = 2.5, *, cancelled=None) -> bool:
    """Submit at most one capture. Never queue work behind the preceding utterance."""
    global _prefetch_thread

    def run():
        global _prefetched, _prefetch_thread
        try:
            entry = _capture_prefetch(epoch, ttl_s)
            with _STATE:
                if epoch == _prefetch_epoch:
                    _prefetched = entry
        except Exception:
            _LOG.debug("Foreground OCR prefetch failed", exc_info=True)
        finally:
            with _STATE:
                _prefetch_thread = None

    with _STATE:
        if _prefetch_thread is not None or (cancelled and cancelled()):
            return False
        cancel_prefetch()
        epoch = _prefetch_epoch
        thread = threading.Thread(target=run, name="freefall-ocr-prefetch", daemon=True)
        _prefetch_thread = thread
    try:
        thread.start()
    except RuntimeError:
        with _STATE:
            _prefetch_thread = None
        _LOG.debug("Cannot start OCR prefetch", exc_info=True)
        return False
    return True


def _take_prefetch(hwnd, display):
    global _prefetched
    with _STATE:
        entry, _prefetched = _prefetched, None
        if entry is None and _prefetch_thread is not None:
            cancel_prefetch()
        epoch = _prefetch_epoch
    if (not entry or entry.hwnd != hwnd or entry.display != display
            or time.monotonic() - entry.timestamp >= entry.ttl_s):
        return None
    try:
        if _foreground() == (hwnd, entry.rect):
            return entry, epoch
    except Exception:
        _LOG.debug("Foreground changed during prefetch lookup", exc_info=True)
    return None


def observe_window_boxes(hwnd, rect, *, use_prefetch=True, exclude_rect=None, raw_words=False, rapid_fallback=False):
    """Return only client-area text, with boxes in physical desktop coordinates."""
    from .backends import MSSBackend, make_backend
    from .displays import pick_display

    left, top, right, bottom = rect
    cached = _take_prefetch(hwnd, pick_display(0)) if use_prefetch else None
    if cached:
        entry, epoch = cached
        display = entry.display
        sx, sy = display.width_pt / entry.size[0], display.height_pt / entry.size[1]
        boxes = [replace(box, bbox=tuple(round((display.x + v * sx) if i % 2 == 0 else (display.y + v * sy))
                                         for i, v in enumerate(box.bbox))) for box in entry.ocr_result]
        if epoch != _prefetch_epoch:
            raise InterruptedError
    else:
        width, height = right - left, bottom - top
        backend = make_backend("auto")
        try:
            image = backend.grab_region(left, top, width, height, max(width, height))
        finally:
            if getattr(backend, "supports_wgc_frame", False) is True:
                backend.close()
            MSSBackend.close_current_thread_handle()
        if image.size != (width, height):
            raise ValueError("Window resized")
        limit = EXPLORER_WINRT_LIMIT if raw_words else _window_winrt_limit(hwnd)

        def read_window():
            try:
                words = _read_region(image, rect, "winrt_roi", limit)
            except (TimeoutError, InterruptedError):
                raise
            except Exception:
                if not rapid_fallback:
                    raise
                words = []
            if rapid_fallback and not any(b.text.strip() for b in words):
                return _read_region(image, rect, "rapid_fast", 1024)
            return words

        boxes = _bounded(read_window, 2.5)
        if isinstance(boxes, OCRResult):
            raise TimeoutError
    visible = []
    for box in boxes:
        x, y, r, b = box.bbox
        if not (left <= x < r <= right and top <= y < b <= bottom):
            continue
        if exclude_rect and x < exclude_rect[2] and r > exclude_rect[0] and y < exclude_rect[3] and b > exclude_rect[1]:
            continue
        visible.append(box)
    if raw_words:
        # Local Explorer matching needs word boundaries to separate the details columns.
        return visible
    # WinRT often splits CJK labels into single characters. Prefer contiguous runs.
    runs = stitch_wide_kerning_lines(visible)[len(visible):]
    grouped = {bounds for run in runs for _, _, bounds in run.sub_spans}
    return sorted(runs + [b for b in visible if b.bbox not in grouped], key=lambda b: (b.bbox[1], b.bbox[0]))


def take_prefetched_match(hwnd, display, query, exclude_rect=None):
    """Consume one snapshot. A miss or ambiguity goes through all live OCR tiers."""
    started = time.perf_counter()
    cached = _take_prefetch(hwnd, display)
    if not cached:
        return None
    entry, epoch = cached
    try:
        hit = match_ocr_boxes(query, list(entry.ocr_result), strict=True, focus=entry.focus,
                              tier=entry.ocr_result[0].tier,
                              exclude_rect=image_rect(exclude_rect, display, entry.size))
        with _STATE:
            if not hit or epoch != _prefetch_epoch or time.monotonic() - entry.timestamp >= entry.ttl_s:
                return None
        _LOG.debug("Foreground OCR prefetch hit hwnd=%s", hwnd)
        return replace(hit, cache_hit=True, elapsed_ms=(time.perf_counter() - started) * 1000), entry.size
    except Exception:
        _LOG.debug("OCR prefetch lookup failed", exc_info=True)
    return None


def search_text(img, query, *, timeout_s=4.0, recapture=None, cancelled=None,
                hwnd=None, dpi_scale=1.0, timing=None, **kwargs) -> OCRResult:
    """Structured API. Keep the legacy hit/None interface for image-only callers."""
    q = _normalize(query)
    if not q or (len(q) == 1 and q not in SINGLE_CHAR_WHITELIST):
        return OCRResult("empty")

    def scan(extra=False):
        _JOB.cancelled = cancelled
        _JOB.window = hwnd, dpi_scale
        _JOB.timing = timing
        _JOB.deadline = deadline
        if cancelled and cancelled():
            return OCRResult("empty")
        frame = recapture() if extra else img
        if cancelled and cancelled():
            return OCRResult("empty")
        if generation != _OCR_CACHE.generation:
            return OCRResult("timeout")
        if extra:
            if frame.size != img.size:
                return OCRResult("timeout")
            kwargs["bypass_cache"] = True
        hit = find_text_on_image(frame, query, **kwargs)
        if isinstance(hit, OCRResult):
            return hit
        if getattr(hit, "status", None) in {"timeout", "ambiguous", "empty"}:
            return OCRResult(hit.status)
        return OCRResult("ok", hit) if hit else OCRResult("empty")

    deadline = time.monotonic() + timeout_s
    generation = _OCR_CACHE.generation
    result = _bounded(scan, timeout_s)
    if result.status == "empty" and not result.readable and recapture and not (cancelled and cancelled()):
        # A miss contributes no candidate. Merge one fresh frame into that empty set.
        remaining = min(0.145, deadline - time.monotonic())
        if remaining <= 0 or generation != _OCR_CACHE.generation:
            return OCRResult("timeout")
        result = _bounded(lambda: scan(True), remaining)
    return result


def find_text_on_image(
    img: Image.Image,
    query: str,
    *,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
    focus_rect: tuple[float, float, float, float] | None = None,
    bypass_cache: bool = False,
    hwnd=None, dpi_scale=1.0, mode="default", timeout_s=4.0,
) -> OCRMatch | None:
    """Keep the image-only API hit/None. A structured scan may also report a readable miss."""
    if not hasattr(_JOB, "token"):
        return search_text(img, query, timeout_s=timeout_s, min_score=min_score,
                           exclude_rect=exclude_rect, focus_rect=focus_rect, bypass_cache=bypass_cache,
                           hwnd=hwnd, dpi_scale=dpi_scale, mode=mode).match
    hwnd, dpi_scale = getattr(_JOB, "window", (hwnd, dpi_scale))
    q = _normalize(query)
    if sys.platform != "win32" or not q or (len(q) == 1 and q not in SINGLE_CHAR_WHITELIST):
        return None
    started = time.perf_counter()
    full = (0, 0, img.width, img.height)
    focus = full
    if focus_rect is not None:
        x1, y1, x2, y2 = map(round, focus_rect)
        rect = (
            max(0, min(img.width, x1)),
            max(0, min(img.height, y1)),
            max(0, min(img.width, x2)),
            max(0, min(img.height, y2)),
        )
        if rect[2] > rect[0] and rect[3] > rect[1]:
            focus = rect

    passes = []
    winrt_limit = EXPLORER_WINRT_LIMIT if mode == "explorer" else 1600
    if mode == "explorer":
        # Explorer opens are scoped to the current folder. Never search an unrelated
        # window behind it. Use full-frame recognition only without a usable crop.
        if focus != full:
            passes.extend([("winrt_roi", focus, winrt_limit), ("rapid_fast", focus, 1024),
                           ("rapid_high", focus, RAPID_MAX_SIDE)])
        else:
            passes.extend([("winrt_full", full, winrt_limit), ("rapid_fast", full, RAPID_MAX_SIDE),
                           ("rapid_high", full, RAPID_MAX_SIDE)])
    else:
        # Run fast WinRT (ROI then full screen) before slow RapidOCR fallback so
        # a missed background ROI never burns the whole budget before full-screen scan.
        if focus != full:
            passes.append(("winrt_roi", focus, winrt_limit))
        passes.append(("winrt_full", full, winrt_limit))
        if focus != full:
            passes.extend([("rapid_fast", focus, 1024), ("rapid_high", focus, RAPID_MAX_SIDE)])
        passes.extend([("rapid_fast", full, RAPID_MAX_SIDE), ("rapid_high", full, RAPID_MAX_SIDE)])
    with _STATE:
        _worker()
        generation = _OCR_CACHE.generation
    regions = {}
    deadline = getattr(_JOB, "deadline", None)
    winrt_succeeded = False
    for tier, roi, limit in passes:
        _worker()
        if _JOB.cancelled and _JOB.cancelled():
            return None
        if not tier.startswith("winrt") and deadline is not None:
            remaining = deadline - time.monotonic()
            # When WinRT ran normally, require enough budget before starting slow RapidOCR.
            # If WinRT itself errored out, still permit rapid_fast while any budget remains.
            min_needed = RAPID_MIN_BUDGET_S if (winrt_succeeded or tier != "rapid_fast") else 0.0
            if remaining <= 0.0 or remaining < min_needed:
                continue
        if roi not in regions:
            region = img if roi == full else img.crop(roi)
            thumb = compute_thumbnail(region)
            digest = _thumbnail_hash(thumb)
            regions[roi] = region, digest, thumb
        region, digest, thumb = regions[roi]
        # Isolate even empty full-screen passes by focus and exclusion.
        key = (hwnd, roi, dpi_scale, mode, generation, focus_rect, exclude_rect, limit, img.size)
        boxes = None if bypass_cache else _OCR_CACHE.get(key, tier, digest, thumb, region.size)
        cached = boxes is not None
        if not cached:
            timing = getattr(_JOB, "timing", None)
            engine = "WinRT" if tier.startswith("winrt") else "RapidOCR"
            if timing is not None:
                timing["active"] = (engine, time.perf_counter())
            try:
                boxes = _read_region(region, roi, tier, limit)
            except TimeoutError:
                raise
            except Exception:
                continue  # A missing language pack or runtime need not disable other tiers.
            finally:
                if timing is not None:
                    _, begin = timing.pop("active")
                    timing[engine] = timing.get(engine, 0.0) + (time.perf_counter() - begin) * 1000
            _OCR_CACHE.put(key, tier, digest, boxes, generation=generation, thumb=thumb, frame_size=region.size)
        if tier.startswith("winrt"):
            winrt_succeeded = True
        hit = match_ocr_boxes(query, boxes, min_score=min_score, exclude_rect=exclude_rect, tier=tier,
                              strict=True, focus=focus)
        if hit:
            return replace(hit, elapsed_ms=(time.perf_counter() - started) * 1000, cache_hit=cached)
        if mode in {"explorer", "opening"} and tier.startswith("winrt") and any(b.text.strip() for b in boxes):
            # The native scan was readable. Don't spend the remaining budget
            # on RapidOCR, full-screen fallback or a speculative contrast pass.
            return OCRResult("empty", readable=True)
    return None
