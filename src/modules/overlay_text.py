"""Readable text on video frames: a darkened box behind single-weight text.

The old way, a thick black putText under a thin coloured one at the same
origin, doesn't line up: OpenCV's Hershey text advances further per glyph
the thicker the stroke, so the black copy drifts right along the line and
the warning reads as two offset texts (seen 2026-12-09 on the camera
preview's "DROPPED N FRAMES"). A box has nothing to drift. cv2 + numpy only,
so every camera type can use it (basler doesn't load picamera2).
"""

from __future__ import annotations

import cv2
import numpy as np

FONT = cv2.FONT_HERSHEY_SIMPLEX


def draw_boxed_text(frame: np.ndarray, text: str, org: tuple[int, int],
                    scale: float, colour: tuple, thickness: int = 1,
                    pad: int = 3, darken: int = 3) -> None:
    """Draw `text` with its baseline at `org` (as cv2.putText), over the
    frame darkened to 1/`darken` in a box `pad` px around the text."""
    (tw, th), base = cv2.getTextSize(text, FONT, scale, thickness)
    x, y = org
    h, w = frame.shape[:2]
    x0, y0 = max(0, x - pad), max(0, y - th - pad)
    x1, y1 = min(w, x + tw + pad), min(h, y + base + pad)
    if x1 > x0 and y1 > y0:
        roi = frame[y0:y1, x0:x1]
        np.floor_divide(roi, darken, out=roi)
    cv2.putText(frame, text, org, FONT, scale, colour, thickness, cv2.LINE_AA)
