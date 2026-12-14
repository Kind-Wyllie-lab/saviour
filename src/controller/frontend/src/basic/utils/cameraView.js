// Camera view model v3 (plans/camera-mode-crop-model.md): sensor mode →
// crop in sensor pixels → output scale → fps. JS twin of the module's
// src/modules/crop_geometry.py (output_size, view_rect, native_size); the
// module has the last word, these are for the editor's live readouts.

export const WIDTH_ALIGN = 32;
export const MIN_OUTPUT_DIM = 64;
export const MIN_CROP_PX = 64;

const even = (v) => Math.max(2, Math.floor(Math.round(v) / 2) * 2);

/** A v3 crop dict's rectangle [x, y, w, h], or null for the full view. */
export function cropRect(crop) {
  if (!crop || crop.v !== 3) return null;
  const { x, y, width, height } = crop;
  return [x, y, width, height].every((v) => typeof v === "number") ? [x, y, width, height] : null;
}

/** `rect` clipped to `limits` ([x, y, w, h]); null if under MIN_CROP_PX. */
export function intersect(rect, limits) {
  const [x, y, w, h] = rect;
  const [lx, ly, lw, lh] = limits;
  const x0 = Math.max(x, lx);
  const y0 = Math.max(y, ly);
  const x1 = Math.min(x + w, lx + lw);
  const y1 = Math.min(y + h, ly + lh);
  if (x1 - x0 < MIN_CROP_PX || y1 - y0 < MIN_CROP_PX) return null;
  return [Math.round(x0), Math.round(y0), even(x1 - x0), even(y1 - y0)];
}

/** The sensor rectangle recorded in a mode: the crop clipped to its view, or the whole view. */
export function viewRect(rect, limits) {
  if (!rect || !limits) return limits;
  return intersect(rect, limits) ?? limits;
}

/** Pixels the mode reads for `rect` (the size at 100 %). */
export function nativeSize(rect, mode) {
  const [, , lw, lh] = mode.crop_limits;
  return [rect[2] * mode.size[0] / lw, rect[3] * mode.size[1] / lh];
}

/** Recorded size for `rect` at `scale` (never upscaled): width ×32, height even. */
export function outputSize(rect, mode, scale) {
  const [nw] = nativeSize(rect, mode);
  const s = Math.min(1, Math.max(0.01, Number(scale) || 1));
  const aspect = rect[2] / rect[3];
  // Nearest multiple of WIDTH_ALIGN, never more than the mode reads.
  let w = Math.max(MIN_OUTPUT_DIM, Math.round((nw * s) / WIDTH_ALIGN) * WIDTH_ALIGN);
  w = Math.min(w, Math.floor((nw + 0.5) / WIDTH_ALIGN) * WIDTH_ALIGN || MIN_OUTPUT_DIM,
    Math.floor(mode.size[0] / WIDTH_ALIGN) * WIDTH_ALIGN);
  let h = Math.max(MIN_OUTPUT_DIM, even(w / aspect));
  h = Math.min(h, Math.floor(mode.size[1] / 2) * 2);
  return [w, h];
}

/** Highest whole fps at an output size under the Pi's caps ({rate, fps}), or null. */
export function capFps(caps, w, h) {
  if (!caps || !w || !h) return null;
  const c = [];
  if (caps.rate) c.push(Math.floor(caps.rate / (w * h)));
  if (caps.fps) c.push(Math.floor(caps.fps));
  return c.length ? Math.max(1, Math.min(...c)) : null;
}

/** The sensor's full extent: pixel_array if known, else the union of the modes' views. */
export function sensorExtent(modes, pixelArray) {
  if (pixelArray?.length === 2) return [0, 0, pixelArray[0], pixelArray[1]];
  if (!modes?.length) return null;
  const xs = modes.map((m) => m.crop_limits[0] + m.crop_limits[2]);
  const ys = modes.map((m) => m.crop_limits[1] + m.crop_limits[3]);
  return [0, 0, Math.max(...xs), Math.max(...ys)];
}

/** One-line mode description for lists and summaries. */
export function modeLabel(mode) {
  if (!mode) return "";
  const view = (mode.fov_pct ?? 100) >= 100 ? "full view" : `${mode.fov_pct}% of the sensor`;
  const bin = mode.binning > 1 ? ` · ${mode.binning}×${mode.binning} binned` : "";
  return `${mode.size[0]}×${mode.size[1]} · up to ${Math.floor(mode.fps)} fps · ${view}${bin}`;
}
