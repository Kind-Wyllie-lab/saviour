"""
Pure geometry for the camera crop / digital zoom (libcamera ScalerCrop).

No picamera2 or hardware here, so it's unit-testable anywhere. Rectangles are
(x, y, width, height) tuples in **sensor** pixel coordinates (the space
ScalerCrop and a sensor mode's `crop_limits` use) unless a name says
"normalised", which means fractions 0..1 of a mode's `crop_limits`.

The invariant everything here serves: the ScalerCrop sent to libcamera
always has the *output's* aspect ratio. The ISP scales the ScalerCrop
rectangle to the output size, so any aspect mismatch stretches the image.
Found 2026-10-09 on an IMX477 (4:3 sensor mode, 16:9 output): the old code
treated the mode's full 4:3 area as "uncropped", but libcamera's default for
a 16:9 output is a centred 16:9 band -- so a whole-frame crop squashed the
picture, and "clear crop" restored the squashed 4:3 area instead of the
original view (docs/CHANGELOG.md, "Crop editor rework").
"""

from __future__ import annotations

import math

Rect = tuple[int, int, int, int]

# Aspect presets offered by the crop editor (width / height). "free" = any.
ASPECT_PRESETS = {
    "free": None,
    "1:1": 1.0,
    "4:3": 4 / 3,
    "16:9": 16 / 9,
    "3:4": 3 / 4,
    "9:16": 9 / 16,
}

# Output dimensions are rounded to these multiples: picamera2 otherwise
# "adjusts" the requested main-stream size itself, and the H.264 encoder
# needs even dimensions.
WIDTH_ALIGN = 32
HEIGHT_ALIGN = 2
MIN_OUTPUT_DIM = 64
# Smallest crop the editor may save, as a fraction of the field of view.
MIN_NORMALISED = 0.02


def _even(v: float) -> int:
    return max(2, int(round(v)) // 2 * 2)


def fit_aspect(rect: Rect, aspect: float, limits: Rect) -> Rect:
    """The largest rectangle of `aspect` (w/h) centred on `rect` that lies
    inside `rect` -- i.e. trim the over-long side ("cover", so the drawn
    region fills the output with nothing added) -- then clamped inside
    `limits`. Used whenever a crop's aspect doesn't match the output."""
    x, y, w, h = rect
    if w <= 0 or h <= 0 or aspect <= 0:
        return default_crop(limits, aspect)
    if w / h > aspect:
        nw, nh = h * aspect, h
    else:
        nw, nh = w, w / aspect
    cx, cy = x + w / 2, y + h / 2
    return clamp_rect((round(cx - nw / 2), round(cy - nh / 2),
                       _even(nw), _even(nh)), limits)


def default_crop(limits: Rect, aspect: float) -> Rect:
    """What libcamera shows with no ScalerCrop set: the largest centred
    rectangle of the output's aspect inside the sensor mode's crop_limits.
    This -- not the full crop_limits -- is the "uncropped" view whenever the
    mode's aspect differs from the output's."""
    lx, ly, lw, lh = limits
    if lw / lh > aspect:
        w, h = lh * aspect, lh
    else:
        w, h = lw, lw / aspect
    w, h = _even(min(w, lw)), _even(min(h, lh))
    return (lx + (lw - w) // 2, ly + (lh - h) // 2, w, h)


def clamp_rect(rect: Rect, limits: Rect) -> Rect:
    """Shift (then, if still too big, shrink) `rect` to lie inside `limits`."""
    lx, ly, lw, lh = limits
    x, y, w, h = rect
    w, h = max(2, min(w, lw)), max(2, min(h, lh))
    x = min(max(x, lx), lx + lw - w)
    y = min(max(y, ly), ly + lh - h)
    return (int(x), int(y), int(w), int(h))


def normalised_to_sensor(norm: dict, limits: Rect) -> Rect:
    """A crop stored as fractions of `limits` -> sensor pixels."""
    lx, ly, lw, lh = limits
    x = lx + float(norm["x"]) * lw
    y = ly + float(norm["y"]) * lh
    w = float(norm["width"]) * lw
    h = float(norm["height"]) * lh
    return clamp_rect((round(x), round(y), _even(w), _even(h)), limits)


def legacy_to_normalised(crop: dict, limits: Rect) -> dict:
    """Convert a pre-2026-10 crop (pixel coordinates on the editor's
    snapshot, plus preview_width/height) to the normalised form. That
    snapshot showed the *default* view for the output size of the day,
    i.e. `default_crop(limits, preview aspect)`, so map through that band
    with one scale factor (the band and the preview share an aspect)."""
    pw = float(crop.get("preview_width") or 0)
    ph = float(crop.get("preview_height") or 0)
    if pw <= 0 or ph <= 0:
        raise ValueError("legacy crop has no preview size")
    bx, by, bw, bh = default_crop(limits, pw / ph)
    scale = bw / pw
    lx, ly, lw, lh = limits
    return {
        "x": (bx + float(crop["x"]) * scale - lx) / lw,
        "y": (by + float(crop["y"]) * scale - ly) / lh,
        "width": float(crop["width"]) * scale / lw,
        "height": float(crop["height"]) * scale / lh,
    }


def validate_normalised(norm: dict) -> dict:
    """Clean and range-check an editor rectangle; raises ValueError."""
    try:
        x, y = float(norm["x"]), float(norm["y"])
        w, h = float(norm["width"]), float(norm["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("crop needs numeric x, y, width, height") from exc
    if not all(math.isfinite(v) for v in (x, y, w, h)):
        raise ValueError("crop values must be finite")
    if w < MIN_NORMALISED or h < MIN_NORMALISED:
        raise ValueError("crop is too small")
    eps = 1e-6
    if x < -eps or y < -eps or x + w > 1 + eps or y + h > 1 + eps:
        raise ValueError("crop must lie inside the field of view")
    x, y = max(0.0, x), max(0.0, y)
    return {"x": x, "y": y, "width": min(w, 1 - x), "height": min(h, 1 - y)}


def output_size_for_crop(sensor_rect: Rect, limits: Rect, mode_size: tuple[int, int],
                         base_size: tuple[int, int]) -> tuple[int, int]:
    """Recorded resolution for a crop (option (b) in the plan): the crop's
    own aspect ratio, about the same pixel count as the uncropped output
    (`base_size`), but never more pixels than the sensor mode actually
    reads for that region (no pointless upscaling) and never larger than
    the mode. Width aligned to WIDTH_ALIGN, height even."""
    _sx, _sy, sw, sh = sensor_rect
    _lx, _ly, lw, lh = limits
    mode_w, mode_h = mode_size
    aspect = sw / sh
    native_px = (sw * mode_w / lw) * (sh * mode_h / lh)
    target_px = min(base_size[0] * base_size[1], native_px)
    h = math.sqrt(target_px / aspect)
    w = h * aspect
    # Fit inside the mode, keeping the aspect.
    shrink = min(1.0, mode_w / w, mode_h / h)
    w, h = w * shrink, h * shrink
    out_w = max(MIN_OUTPUT_DIM, int(w) // WIDTH_ALIGN * WIDTH_ALIGN)
    out_h = max(MIN_OUTPUT_DIM, int(round(out_w / aspect)) // HEIGHT_ALIGN * HEIGHT_ALIGN)
    return out_w, min(out_h, mode_h // HEIGHT_ALIGN * HEIGHT_ALIGN)


# ── View model v3 (plans/camera-mode-crop-model.md) ──────────────────────────
# sensor mode → crop in sensor pixels → output scale → fps. A v3 crop is
# {"v": 3, "x", "y", "width", "height"} in sensor (ScalerCrop) pixels, the
# same space every mode's crop_limits use, so it survives a mode change; or
# {"v": 3, "full": True} for the mode's whole field of view.

VIEW_VERSION = 3
FULL_VIEW = {"v": VIEW_VERSION, "full": True}
MIN_CROP_PX = 64
# Output aspect may differ from the crop's by this much (alignment) before
# the size is re-derived / the ScalerCrop trimmed.
ASPECT_TOLERANCE = 0.005


def is_v3(crop) -> bool:
    return isinstance(crop, dict) and crop.get("v") == VIEW_VERSION


def crop_is_full(crop) -> bool:
    return is_v3(crop) and not all(
        isinstance(crop.get(k), (int, float)) for k in ("x", "y", "width", "height"))


def intersect(rect: Rect, limits: Rect) -> Rect | None:
    """The part of `rect` inside `limits`, even-sized; None if too small."""
    x, y, w, h = rect
    lx, ly, lw, lh = limits
    x0, y0 = max(x, lx), max(y, ly)
    x1, y1 = min(x + w, lx + lw), min(y + h, ly + lh)
    if x1 - x0 < MIN_CROP_PX or y1 - y0 < MIN_CROP_PX:
        return None
    return (int(x0), int(y0), _even(x1 - x0), _even(y1 - y0))


def view_rect(crop, limits: Rect) -> Rect:
    """Sensor rectangle a v3 crop records in a mode with `limits`: the crop
    clipped to what the mode sees, or the whole view (full, or nothing of
    the crop is visible in this mode)."""
    if crop_is_full(crop) or not is_v3(crop):
        return tuple(int(v) for v in limits)
    rect = (round(crop["x"]), round(crop["y"]), round(crop["width"]), round(crop["height"]))
    return intersect(rect, limits) or tuple(int(v) for v in limits)


def native_size(rect: Rect, limits: Rect, mode_size: tuple[int, int]) -> tuple[float, float]:
    """Pixels the mode reads for `rect` (its size at 100 % scale)."""
    return (rect[2] * mode_size[0] / limits[2], rect[3] * mode_size[1] / limits[3])


def output_size(rect: Rect, limits: Rect, mode_size: tuple[int, int],
                scale: float) -> tuple[int, int]:
    """Recorded size for a crop at `scale` (0 < scale <= 1, never upscaled):
    the crop's aspect, width a multiple of WIDTH_ALIGN, height even, inside
    the mode."""
    nw, nh = native_size(rect, limits, mode_size)
    s = min(1.0, max(0.01, float(scale)))
    aspect = rect[2] / rect[3]
    # Nearest multiple of WIDTH_ALIGN (a scale saved as 0.9467 of 2028 is
    # 1919.9: 1920, not 1888), but never more than the mode reads.
    out_w = max(MIN_OUTPUT_DIM, round(nw * s / WIDTH_ALIGN) * WIDTH_ALIGN)
    out_w = min(out_w, int(nw + 0.5) // WIDTH_ALIGN * WIDTH_ALIGN or MIN_OUTPUT_DIM,
                mode_size[0] // WIDTH_ALIGN * WIDTH_ALIGN)
    out_h = max(MIN_OUTPUT_DIM, _even(out_w / aspect))
    out_h = min(out_h, mode_size[1] // HEIGHT_ALIGN * HEIGHT_ALIGN)
    return out_w, out_h


def size_fits(width, height, rect: Rect, limits: Rect, mode_size) -> bool:
    """Whether a stored output size still suits `rect`: same aspect (within
    ASPECT_TOLERANCE) and no bigger than the mode reads for it."""
    try:
        w, h = float(width), float(height)
    except (TypeError, ValueError):
        return False
    if w <= 0 or h <= 0:
        return False
    aspect = rect[2] / rect[3]
    nw, nh = native_size(rect, limits, mode_size)
    return (abs(w / h - aspect) / aspect <= ASPECT_TOLERANCE
            and w <= nw * 1.01 + 2 and h <= nh * 1.01 + 2)


def legacy_view_rect(crop, limits: Rect, aspect: float) -> Rect:
    """What a pre-v3 config records: no crop = the centred band of the
    output's aspect; a v2 / legacy crop = its rectangle, trimmed to the
    output's aspect (the old _target_scaler_crop)."""
    if not crop:
        return default_crop(limits, aspect)
    try:
        norm = (legacy_to_normalised(crop, limits)
                if "preview_width" in crop else crop)
        rect = normalised_to_sensor(norm, limits)
    except (ValueError, TypeError, KeyError):
        return default_crop(limits, aspect)
    if abs(rect[2] / rect[3] - aspect) / aspect > ASPECT_TOLERANCE:
        rect = fit_aspect(rect, aspect, limits)
    return rect


def rect_to_crop(rect: Rect, limits: Rect, aspect_key: str = "free") -> dict:
    """v3 crop dict for a sensor rectangle (full view when it is the mode's
    whole field of view)."""
    if tuple(int(v) for v in rect) == tuple(int(v) for v in limits):
        crop = dict(FULL_VIEW)
    else:
        crop = {"v": VIEW_VERSION, "x": int(rect[0]), "y": int(rect[1]),
                "width": int(rect[2]), "height": int(rect[3])}
    if aspect_key and aspect_key != "free":
        crop["aspect"] = aspect_key
    return crop


def migrate_view(crop, width, height, limits: Rect,
                 mode_size: tuple[int, int]) -> tuple[dict, float]:
    """(v3 crop, output_scale) recording the same view as a pre-v3 config.
    width/height null (a fresh config) = the mode's full view at 100 %."""
    try:
        w, h = float(width), float(height)
    except (TypeError, ValueError):
        w = h = 0.0
    if w <= 0 or h <= 0:
        return dict(FULL_VIEW), 1.0
    rect = legacy_view_rect(crop, limits, w / h)
    aspect_key = crop.get("aspect", "free") if isinstance(crop, dict) else "free"
    nw, _nh = native_size(rect, limits, mode_size)
    scale = round(min(1.0, w / nw), 4) if nw > 0 else 1.0
    return rect_to_crop(rect, limits, aspect_key), scale


def pick_default_mode(modes: list[dict], fps: float) -> int:
    """Index of a sensible starting mode: the widest field of view; among
    those, the largest size that reaches `fps`, else the fastest."""
    if not modes:
        return 0
    def area(m):
        cl = m["crop_limits"]
        return cl[2] * cl[3]
    widest = max(area(m) for m in modes)
    full = [(i, m) for i, m in enumerate(modes) if area(m) >= widest * 0.98]
    fast = [(i, m) for i, m in full if float(m.get("fps", 0)) >= float(fps or 0) - 0.5]
    if fast:
        return max(fast, key=lambda im: im[1]["size"][0] * im[1]["size"][1])[0]
    return max(full, key=lambda im: float(im[1].get("fps", 0)))[0]
