"""Fast offline OCR for <0.5s Windows screen & game-UI text clicking.

Engine priority:
1. `RapidOCR` (PaddleOCR PP-OCRv4 ONNX): excels at colored game buttons, stylized
   Chinese fonts, and illustrated backgrounds (e.g. Arknights launcher / in-game UI),
   runs 100% in-process in RAM with zero temp files or console windows.
2. Fallback: warm background PowerShell WinRT `Windows.Media.Ocr` (`zh-Hans-CN`) worker
   with CJK single-character word stitching.
"""
from __future__ import annotations

import atexit
import difflib
import json
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance, ImageOps

_WORKER_PS = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.FileAccessMode, Windows.Foundation, ContentType=WindowsRuntime]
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
        $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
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
        }
    } catch {
        $resp = @{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
    }
    [Console]::Out.WriteLine($resp)
    [Console]::Out.Flush()
}
'''


@dataclass(frozen=True)
class OCRMatch:
    text: str
    matched_text: str
    score: float
    x: float  # center X in image pixels
    y: float  # center Y in image pixels
    width: float
    height: float


def _normalize(text: str) -> str:
    return "".join(ch.lower() for ch in text if not ch.isspace() and ch not in "·•.,!?;:()[]{}《》「」『』\"'。！？，；：（）【】-_")


def match_ocr_lines(
    lines: list[dict[str, Any]],
    query: str,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
) -> OCRMatch | None:
    """Find best matching bounding box for `query` across WinRT OCR lines (supports CJK word stitching).

    `exclude_rect` is (x1, y1, x2, y2) in image pixel coordinates (e.g. Freefall's own floating
    capsule) so OCR never matches text inside Freefall's own UI.
    """
    q = _normalize(query)
    if not q:
        return None
    if isinstance(lines, dict):
        lines = [lines]

    best: OCRMatch | None = None

    for line in lines:
        if not isinstance(line, dict):
            continue
        words = line.get("words") or []
        if isinstance(words, dict):
            words = [words]
        if not words:
            continue
        # Build normalized character-to-word mapping for exact substring slicing
        norm_words: list[tuple[str, dict[str, Any]]] = []
        for w in words:
            nw = _normalize(str(w.get("t") or ""))
            if nw:
                norm_words.append((nw, w))
        if not norm_words:
            continue

        n = len(norm_words)
        # Try contiguous word spans (covers single-word English and multi-char CJK buttons)
        for i in range(n):
            joined = ""
            min_x = float("inf")
            min_y = float("inf")
            max_x = float("-inf")
            max_y = float("-inf")
            raw_parts: list[str] = []
            for j in range(i, min(n, i + 12)):
                nw, wd = norm_words[j]
                joined += nw
                raw_parts.append(str(wd.get("t") or ""))
                wx = float(wd.get("x", 0.0))
                wy = float(wd.get("y", 0.0))
                ww = float(wd.get("w", 0.0))
                wh = float(wd.get("h", 0.0))
                min_x = min(min_x, wx)
                min_y = min(min_y, wy)
                max_x = max(max_x, wx + ww)
                max_y = max(max_y, wy + wh)

                if len(joined) > len(q) + 6:
                    break
                if joined == q:
                    score = 1.0
                elif q in joined and len(joined) <= len(q) + 2:
                    score = 0.94 - 0.03 * (len(joined) - len(q))
                elif len(q) >= 2 and abs(len(joined) - len(q)) <= 2:
                    score = difflib.SequenceMatcher(None, q, joined).ratio()
                else:
                    score = 0.0

                if score >= min_score and (best is None or score > best.score):
                    bw = max(1.0, max_x - min_x)
                    bh = max(1.0, max_y - min_y)
                    cx = min_x + bw / 2.0
                    cy = min_y + bh / 2.0
                    if exclude_rect is not None:
                        ex1, ey1, ex2, ey2 = exclude_rect
                        if ex1 <= cx <= ex2 and ey1 <= cy <= ey2:
                            continue
                    best = OCRMatch(
                        text=query,
                        matched_text="".join(raw_parts),
                        score=round(score, 3),
                        x=cx,
                        y=cy,
                        width=bw,
                        height=bh,
                    )
                    if score >= 1.0:
                        return best
    return best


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


def _to_pinyin_key(text: str) -> str:
    """Convert Chinese text to tone-less pinyin for homophone resilience (e.g. 开始换醒 == 开始唤醒)."""
    try:
        from pypinyin import lazy_pinyin

        return "".join(lazy_pinyin(text)).lower()
    except Exception:
        return ""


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

            threads = max(4, min(8, (os.cpu_count() or 8) // 2 or 4))
            engine = RapidOCR(
                use_cls=False,
                det_limit_side_len=1152 if high_res else 736,
                intra_op_num_threads=threads,
                rec_batch_num=16,
            )
            if high_res:
                _RAPID_HI = engine
            else:
                _RAPID_FAST = engine
            return engine
        except Exception:
            _RAPID_UNAVAILABLE = True
            return None


def _stitch_same_row_boxes(results: list[Any]) -> list[tuple[float, float, float, float, str]]:
    """Build single + horizontally stitched candidate boxes (handles spaced game fonts like '作   战')."""
    parsed: list[tuple[float, float, float, float, str]] = []
    for item in results:
        if not item or len(item) < 2:
            continue
        box, raw_text = item[0], str(item[1] or "").strip()
        if not raw_text:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        parsed.append((min(xs), min(ys), max(xs), max(ys), raw_text))

    candidates = list(parsed)
    # Sort top-to-bottom then left-to-right and stitch nearby boxes on the same visual row
    ordered = sorted(parsed, key=lambda b: (round((b[1] + b[3]) / 2.0 / 16.0), b[0]))
    n = len(ordered)
    for i in range(n):
        x1, y1, x2, y2, txt = ordered[i]
        h = max(8.0, y2 - y1)
        cy = (y1 + y2) / 2.0
        merged_txt = txt
        mx1, my1, mx2, my2 = x1, y1, x2, y2
        for j in range(i + 1, min(n, i + 5)):
            nx1, ny1, nx2, ny2, ntxt = ordered[j]
            ncy = (ny1 + ny2) / 2.0
            nh = max(8.0, ny2 - ny1)
            gap = nx1 - mx2
            if abs(ncy - cy) <= max(h, nh) * 0.65 and -h * 0.4 <= gap <= max(h, nh) * 2.8:
                merged_txt += ntxt
                mx1 = min(mx1, nx1)
                my1 = min(my1, ny1)
                mx2 = max(mx2, nx2)
                my2 = max(my2, ny2)
                candidates.append((mx1, my1, mx2, my2, merged_txt))
            else:
                break
    return candidates


def match_rapidocr_boxes(
    results: list[Any],
    query: str,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
) -> OCRMatch | None:
    """Find best matching box from RapidOCR `[(quad, text, conf), ...]` results.

    Supports exact match, same-row spaced-font stitching, icon-prefixed buttons ('品登录'),
    character fuzzy similarity, and Mandarin pinyin homophone matching ('做战' == '作战').
    """
    q = _normalize(query)
    if not q or not results:
        return None
    q_has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in q)
    q_py = _to_pinyin_key(q) if q_has_cjk else ""
    best: OCRMatch | None = None

    for min_x, min_y, max_x, max_y, raw_text in _stitch_same_row_boxes(results):
        norm = _normalize(raw_text)
        if not norm:
            continue
        bw = max(1.0, max_x - min_x)
        bh = max(1.0, max_y - min_y)

        cx = min_x + bw / 2.0
        cy = min_y + bh / 2.0
        if norm == q:
            score = 1.0
        elif q in norm and len(norm) <= len(q) + 6:
            # Handle icon-prefixed or padded buttons like "品登录" or "▶ 开始游戏"
            idx = norm.find(q)
            cx = min_x + ((idx + len(q) / 2.0) / max(1, len(norm))) * bw
            score = max(0.84, 0.96 - 0.02 * (len(norm) - len(q)))
        else:
            score = 0.0
            if len(q) >= 2 and abs(len(norm) - len(q)) <= 2:
                score = difflib.SequenceMatcher(None, q, norm).ratio()
            # Mandarin pinyin homophone matching for ASR / stylized game-font resilience
            if q_py and len(norm) >= 2 and abs(len(norm) - len(q)) <= 2:
                n_py = _to_pinyin_key(norm)
                if n_py:
                    if n_py == q_py:
                        score = max(score, 0.93)
                    elif q_py in n_py and len(norm) <= len(q) + 2:
                        score = max(score, 0.86)
                    else:
                        py_sim = difflib.SequenceMatcher(None, q_py, n_py).ratio()
                        if py_sim >= 0.84:
                            score = max(score, round(py_sim * 0.92, 3))

        if score < min_score:
            continue
        if exclude_rect is not None:
            ex1, ey1, ex2, ey2 = exclude_rect
            if ex1 <= cx <= ex2 and ey1 <= cy <= ey2:
                continue
        if best is None or score > best.score:
            best = OCRMatch(
                text=query,
                matched_text=raw_text.strip(),
                score=round(score, 3),
                x=cx,
                y=cy,
                width=bw,
                height=bh,
            )
            if score >= 1.0:
                return best
    return best


def warm_up_ocr() -> None:
    """Pre-warm fast RapidOCR (preferred) or WinRT OCR worker in background."""
    if sys.platform != "win32":
        return
    if _get_rapid_ocr(high_res=False) is not None:
        return
    try:
        with _WORKER._lock:
            _WORKER._ensure_started()
    except Exception:
        pass


def _run_rapid_pass(
    img: Image.Image,
    query: str,
    *,
    max_edge: int,
    high_res: bool,
    min_score: float,
    exclude_rect: tuple[float, float, float, float] | None,
    enhance: bool = False,
) -> OCRMatch | None:
    rapid = _get_rapid_ocr(high_res=high_res)
    if rapid is None:
        return None
    import numpy as np

    orig_w, orig_h = img.size
    work_img = img.convert("RGB")
    if max(orig_w, orig_h) > max_edge:
        scale = max_edge / float(max(orig_w, orig_h))
        work_img = work_img.resize(
            (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
            Image.Resampling.BILINEAR,
        )
    else:
        scale = 1.0
    if enhance:
        work_img = ImageOps.autocontrast(work_img, cutoff=1)
        work_img = ImageEnhance.Sharpness(work_img).enhance(1.6)
    scaled_exclude = (
        (exclude_rect[0] * scale, exclude_rect[1] * scale, exclude_rect[2] * scale, exclude_rect[3] * scale)
        if exclude_rect is not None
        else None
    )
    res, _ = rapid(np.asarray(work_img), use_cls=False)
    hit = match_rapidocr_boxes(res or [], query, min_score=min_score, exclude_rect=scaled_exclude)
    if hit is None:
        return None
    inv = 1.0 / scale
    return OCRMatch(
        text=hit.text,
        matched_text=hit.matched_text,
        score=hit.score,
        x=hit.x * inv,
        y=hit.y * inv,
        width=hit.width * inv,
        height=hit.height * inv,
    )


def find_text_on_image(
    img: Image.Image,
    query: str,
    *,
    min_score: float = 0.72,
    exclude_rect: tuple[float, float, float, float] | None = None,
    focus_rect: tuple[float, float, float, float] | None = None,
) -> OCRMatch | None:
    """Fast tiered offline OCR locating `query` in `img` pixel coordinates.

    Tier 1 (~0.30s): RapidOCR on active foreground window crop (`focus_rect`, 1024px, det736).
    Tier 2 (~0.37s): RapidOCR on full screen (1024px, det736) for taskbar/desktop/other apps.
    Tier 3 (~0.85s): High-res contrast-enhanced RapidOCR on `focus_rect` (hard stylized game text).
    Tier 4: Windows built-in WinRT OCR (`zh-Hans-CN`) fallback.
    """
    if sys.platform != "win32":
        return None

    orig_w, orig_h = img.size
    crop_box: tuple[int, int, int, int] | None = None
    if focus_rect is not None:
        fx1 = max(0, min(orig_w, int(round(focus_rect[0]))))
        fy1 = max(0, min(orig_h, int(round(focus_rect[1]))))
        fx2 = max(0, min(orig_w, int(round(focus_rect[2]))))
        fy2 = max(0, min(orig_h, int(round(focus_rect[3]))))
        if (fx2 - fx1) >= 200 and (fy2 - fy1) >= 120 and ((fx2 - fx1) * (fy2 - fy1)) < orig_w * orig_h * 0.92:
            crop_box = (fx1, fy1, fx2, fy2)

    def _shift(hit: OCRMatch, ox: int, oy: int) -> OCRMatch:
        return OCRMatch(
            text=hit.text,
            matched_text=hit.matched_text,
            score=hit.score,
            x=hit.x + ox,
            y=hit.y + oy,
            width=hit.width,
            height=hit.height,
        )

    def _rel_exclude(ox: int, oy: int) -> tuple[float, float, float, float] | None:
        if exclude_rect is None:
            return None
        return (exclude_rect[0] - ox, exclude_rect[1] - oy, exclude_rect[2] - ox, exclude_rect[3] - oy)

    # Tier 1: Fast foreground-window crop (~0.30s)
    if crop_box is not None:
        try:
            cropped = img.crop(crop_box)
            hit = _run_rapid_pass(
                cropped,
                query,
                max_edge=1024,
                high_res=False,
                min_score=min_score,
                exclude_rect=_rel_exclude(crop_box[0], crop_box[1]),
            )
            if hit is not None:
                return _shift(hit, crop_box[0], crop_box[1])
        except Exception:
            pass

    # Tier 2: Fast full-screen pass (~0.37s)
    try:
        hit = _run_rapid_pass(
            img,
            query,
            max_edge=1024,
            high_res=False,
            min_score=min_score,
            exclude_rect=exclude_rect,
        )
        if hit is not None:
            return hit
    except Exception:
        pass

    # Tier 3: High-res contrast-enhanced pass on active window (or full screen) for stylized/translucent game fonts
    try:
        target_im = img.crop(crop_box) if crop_box is not None else img
        ox, oy = (crop_box[0], crop_box[1]) if crop_box is not None else (0, 0)
        hit = _run_rapid_pass(
            target_im,
            query,
            max_edge=1600,
            high_res=True,
            min_score=min_score,
            exclude_rect=_rel_exclude(ox, oy),
            enhance=True,
        )
        if hit is not None:
            return _shift(hit, ox, oy) if crop_box is not None else hit
    except Exception:
        pass

    # Tier 4: Fallback to Windows built-in WinRT OCR (zh-Hans-CN)
    fd, tmp_name = tempfile.mkstemp(prefix="ff_ocr_frame_", suffix=".bmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        img.convert("RGB").save(tmp_path, format="BMP")
        lines = _WORKER.recognize_file(tmp_path)
        return match_ocr_lines(lines, query, min_score=min_score, exclude_rect=exclude_rect)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
