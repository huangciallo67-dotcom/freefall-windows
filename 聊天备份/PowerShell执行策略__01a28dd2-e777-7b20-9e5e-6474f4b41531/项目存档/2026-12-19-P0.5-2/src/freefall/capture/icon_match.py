"""Offline popup targets. All returned coordinates are physical desktop pixels."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from PIL import Image

Rect = tuple[int, int, int, int]
MIN_CLOSE_SCORE = 0.78
MIN_CLIENT_WIDTH = 320
MIN_CLIENT_HEIGHT = 240


@dataclass(frozen=True)
class IconMatch:
    bbox: Rect
    score: float

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.bbox
        return (l + r) // 2, (t + b) // 2


def edge_points(rect: Rect) -> list[tuple[int, int]]:
    """Stay inside the client, away from resize handles, toolbars and bottom controls."""
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    if w < MIN_CLIENT_WIDTH or h < MIN_CLIENT_HEIGHT:
        return []
    inset = max(24, round(w * 0.055))
    return [(x, top + round(h * fraction)) for fraction in (0.5, 0.4, 0.6)
            for x in (left + inset, right - 1 - inset)]


def find_blank_edge(image: Image.Image, origin=(0, 0)) -> tuple[int, int] | None:
    left, top = origin
    radius = max(12, min(36, image.height // 45))
    for x, y in edge_points((left, top, left + image.width, top + image.height)):
        u, v = x - left, y - top
        patch = image.crop((u - radius, v - radius, u + radius, v + radius))
        # Reject text, borders and colored controls even at equal luminance.
        if all(hi - lo <= 16 for lo, hi in patch.convert("RGB").getextrema()):
            return x, y
    return None


@lru_cache(maxsize=1)
def _templates():
    import numpy as np

    y, x = np.indices((32, 32), dtype=np.float32)
    distance = np.minimum(abs(y - x), abs(y + x - 31))
    masks = np.stack([np.clip(radius + 0.5 - distance, 0, 1)
                      for radius in (0.6, 1.25, 2.0, 3.0, 4.0, 5.0)]).reshape(-1, 1024)
    masks -= masks.mean(axis=1, keepdims=True)
    return masks / np.linalg.norm(masks, axis=1, keepdims=True)


def find_close_icon(image: Image.Image, origin=(0, 0), *, min_score=MIN_CLOSE_SCORE) -> IconMatch | None:
    """Score both polarities at native candidate scales in the upper right/central popup area."""
    import cv2
    import numpy as np

    w, h = image.size
    x0, y1 = int(w * 0.40), int(h * 0.63)
    if w < 32 or h < 32:
        return None
    gray = np.asarray(image.crop((x0, 0, w, y1)).convert("L"))
    local = cv2.blur(gray, (41, 41))
    templates = _templates()
    best = None
    # Propose stroke components before correlating. Resizing each candidate to
    # the template grid avoids sweeping the entire display at every scale.
    for foreground, background in ((gray, local), (local, gray)):
        mask = cv2.threshold(cv2.subtract(foreground, background), 16, 255, cv2.THRESH_BINARY)[1]
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, a, b = cv2.boundingRect(contour)
            if not (12 <= a <= 128 and 12 <= b <= 128 and abs(a - b) <= max(a, b) * 0.13):
                continue
            if x < 2 or y < 5 or x + a > gray.shape[1] - 5 or y + b >= y1:
                continue
            # Avoid the application close button on custom-drawn title bars.
            if x0 + x + a // 2 > w - max(60, w * 0.04) and y + b // 2 < max(48, h * 0.05):
                continue
            patch = gray[y:y+b, x:x+a]
            sample = cv2.resize(patch, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32).ravel()
            sample -= sample.mean()
            norm = np.linalg.norm(sample)
            if norm < 32 * 10:
                continue
            score = float(np.max(np.abs(templates @ sample)) / norm)
            if score >= min_score and (best is None or score > best.score):
                left, top = origin[0] + x0 + x, origin[1] + y
                best = IconMatch((left, top, left + a, top + b), min(score, 1.0))
    return best
