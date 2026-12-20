"""Compare each frame to the last recognized frame, avoiding cumulative drift."""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Hashable

from PIL import Image, ImageChops, ImageStat


@dataclass(frozen=True)
class DiffMetrics:
    mean_diff: float
    block_max_diff: float
    peak_diff: float
    changed: bool


def compute_thumbnail(img: Image.Image, size: tuple[int, int] = (160, 90)) -> Image.Image:
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    return rgb.resize(size, Image.Resampling.BILINEAR)


def compare_thumbnails(prev: Image.Image | None, curr: Image.Image, *,
                       mean_threshold: float = 1.5, block_threshold: float = 4.5,
                       peak_threshold: float = 10.0, grid: tuple[int, int] = (8, 6)) -> DiffMetrics:
    if prev is None or prev.size != curr.size:
        return DiffMetrics(255., 255., 255., True)
    diff = ImageChops.difference(prev, curr)
    stats = ImageStat.Stat(diff)
    mean = sum(stats.mean) / 3
    peak = max(hi for _, hi in stats.extrema)
    w, h = diff.size
    nx, ny = min(grid[0], w), min(grid[1], h)
    block = 0.
    if peak:
        for y in range(ny):
            for x in range(nx):
                tile = diff.crop((x*w//nx, y*h//ny, (x+1)*w//nx, (y+1)*h//ny))
                if tile.getbbox():
                    block = max(block, sum(ImageStat.Stat(tile).mean) / 3)
    return DiffMetrics(mean, block, peak, mean >= mean_threshold or block >= block_threshold
                       or peak >= peak_threshold)


class FrameDiffDetector:
    def __init__(self, ttl_s: float = 2.5, max_entries: int = 8, mean_threshold: float = 1.5,
                 block_threshold: float = 4.5, peak_threshold: float = 10.,
                 grid: tuple[int, int] = (8, 6), thumb_size: tuple[int, int] = (160, 90),
                 lock: threading.RLock | None = None):
        self._lock = lock or threading.RLock()
        self.ttl_s, self.max_entries = ttl_s, max_entries
        self.thumb_size = thumb_size
        self._options = dict(mean_threshold=mean_threshold, block_threshold=block_threshold,
                             peak_threshold=peak_threshold, grid=grid)
        self._entries: OrderedDict[Hashable, tuple[float, Any, Image.Image, tuple[Any, ...]]] = OrderedDict()
        self.generation = 0
        self._stats = dict(exact_hits=0, diff_hits=0, misses=0, invalidations=0)

    def get(self, scope_key: Hashable, frame_hash: Any, thumb: Image.Image, *,
            now: float) -> tuple[list[Any] | None, DiffMetrics | None]:
        with self._lock:
            entry = self._entries.get(scope_key)
            if not entry or now >= entry[0]:
                self._entries.pop(scope_key, None)
                self._stats["misses"] += 1
                return None, None
            _, digest, previous, boxes = entry
            exact = digest == frame_hash
            metrics = (DiffMetrics(0., 0., 0., False) if exact else
                       compare_thumbnails(previous, thumb, **self._options))
            if not metrics.changed:
                self._entries.move_to_end(scope_key)
                self._stats["exact_hits" if exact else "diff_hits"] += 1
                return list(boxes), metrics
            self._stats["misses"] += 1
            return None, metrics

    def put(self, scope_key: Hashable, frame_hash: Any, thumb: Image.Image, boxes: list[Any], *,
            now: float, generation: int | None = None) -> None:
        with self._lock:
            if generation is not None and generation != self.generation:
                return
            self._entries[scope_key] = (now + self.ttl_s, frame_hash, thumb.copy(), tuple(boxes))
            self._entries.move_to_end(scope_key)
            while len(self._entries) > max(0, self.max_entries):
                self._entries.popitem(last=False)

    def invalidate(self, reason: str = "manual") -> int:
        with self._lock:
            self.generation += 1
            self._entries.clear()
            self._stats["invalidations"] += 1
            return self.generation

    def stats(self) -> dict[str, int]:
        with self._lock:
            return self._stats.copy()
