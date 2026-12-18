import { useEffect, useMemo, useRef, useState } from "react";
import socket from "/src/socket";
import "./ViewEditorModal.css";
import StreamImage from "/src/basic/components/StreamImage/StreamImage";
import CameraLimitsChart from "/src/basic/components/ConfigCard/CameraConfigCard/CameraLimitsChart";
import { cameraPort, snapshotUrl as snapshotUrlFor } from "/src/basic/utils/streamUrls";
import {
  capFps, cropRect, intersect, modeLabel, nativeSize, outputSize, sensorExtent, viewRect,
} from "/src/basic/utils/cameraView";

/**
 * View editor: the one place a camera's image is set
 * (plans/camera-mode-crop-model.md). Sensor mode → crop → output scale →
 * frame rate, saved together with set_camera_view.
 *
 * While open, the module shows the chosen mode's whole field of view on the
 * preview (set_crop_editing, with mode_index to preview another mode before
 * saving); the snapshot is displayed at the view's own aspect. The crop is
 * kept in sensor pixels (libcamera ScalerCrop space, shared by every mode),
 * so it survives a mode change, clipped to what the new mode sees.
 */

const ASPECTS = [
  { key: "free", label: "Free", ratio: null },
  { key: "1:1", label: "1:1", ratio: 1 },
  { key: "4:3", label: "4:3", ratio: 4 / 3 },
  { key: "16:9", label: "16:9", ratio: 16 / 9 },
  { key: "3:4", label: "3:4", ratio: 3 / 4 },
  { key: "9:16", label: "9:16", ratio: 9 / 16 },
];
const SCALES = [1, 0.75, 0.5, 0.25];
const ALIGN = [
  ["top-left", 0, 0], ["top", 0.5, 0], ["top-right", 1, 0],
  ["left", 0, 0.5], ["centre", 0.5, 0.5], ["right", 1, 0.5],
  ["bottom-left", 0, 1], ["bottom", 0.5, 1], ["bottom-right", 1, 1],
];
const ALIGN_ARROWS = { "top-left": "↖", top: "↑", "top-right": "↗", left: "←", centre: "•",
  right: "→", "bottom-left": "↙", bottom: "↓", "bottom-right": "↘" };
const MIN = 0.02;                 // smallest crop side while dragging, fraction of the view
const KEEPALIVE_MS = 30_000;      // module reverts the full view after 90 s
const CORNERS = ["nw", "ne", "sw", "se"];
const EDGES = ["n", "s", "e", "w"];

const clamp01 = (v) => Math.min(1, Math.max(0, v));

// Shrink/position a fraction rect so it fits inside the view.
function fitInside(r) {
  let { x, y, width, height } = r;
  const s = Math.min(1, 1 / width, 1 / height);
  width *= s;
  height *= s;
  x = Math.min(Math.max(0, x), 1 - width);
  y = Math.min(Math.max(0, y), 1 - height);
  return { x, y, width, height };
}

// Largest fraction rect of sensor aspect `ratio` centred on `r`, inside it.
function refitToRatio(r, ratio, k) {
  if (!ratio) return r;
  const cx = r.x + r.width / 2;
  const cy = r.y + r.height / 2;
  let w = r.width;
  let h = (w * k) / ratio;
  if (h > r.height) {
    h = r.height;
    w = (h * ratio) / k;
  }
  return fitInside({ x: cx - w / 2, y: cy - h / 2, width: w, height: h });
}

const toFrac = (rect, L) => ({
  x: (rect[0] - L[0]) / L[2], y: (rect[1] - L[1]) / L[3], width: rect[2] / L[2], height: rect[3] / L[3],
});
const toSensor = (f, L) => [
  Math.round(L[0] + f.x * L[2]), Math.round(L[1] + f.y * L[3]),
  Math.round(f.width * L[2]), Math.round(f.height * L[3]),
];
const sameRect = (a, b) => a && b && a.every((v, i) => Math.abs(v - b[i]) <= 2);

export default function ViewEditorModal({
  moduleIp, moduleId, open, onClose, sensorModes = [], pixelArray = null, caps = null, moduleType = null,
}) {
  const viewerRef = useRef(null);
  const stageRef = useRef(null);
  const dragRef = useRef(null);
  const initRef = useRef(false);
  const modeRef = useRef(null);

  const [info, setInfo] = useState(null);        // crop_editing status from the module
  const [modeIdx, setModeIdx] = useState(null);  // chosen sensor mode
  const [rect, setRect] = useState(null);        // crop [x, y, w, h] sensor px; null = full view
  const [aspectKey, setAspectKey] = useState("free");
  const [scale, setScale] = useState(1);
  const [fps, setFps] = useState(30);
  const [fitWidth, setFitWidth] = useState("");
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [switching, setSwitching] = useState(false);
  const [snapshotKey, setSnapshotKey] = useState(0);
  const [stageSize, setStageSize] = useState({ w: 0, h: 0 });

  const client = info?.sync_mode === "client";
  const mode = modeIdx != null ? sensorModes[modeIdx] : null;
  const ML = mode?.crop_limits ?? null;           // chosen mode's view, sensor px
  const SL = info?.limits ?? null;                // what the preview shows now
  const k = SL ? SL[2] / SL[3] : 16 / 9;          // stage aspect (w/h)
  const ratio = ASPECTS.find((a) => a.key === aspectKey)?.ratio ?? null;
  const effRect = ML ? viewRect(rect, ML) : null; // what would be recorded
  const isFull = !effRect || sameRect(effRect, ML);
  const effCaps = caps ?? (info?.caps?.max_pixel_rate || info?.caps?.max_fps
    ? { rate: Number(info.caps.max_pixel_rate) || null, fps: Number(info.caps.max_fps) || null }
    : null);

  const snapshotUrl = useMemo(
    () => (moduleIp ? `${snapshotUrlFor(moduleIp, { port: cameraPort(moduleId) })}&k=${snapshotKey}` : null),
    [moduleIp, moduleId, snapshotKey],
  );

  // Enter full-view editing on open (refreshed every 30 s); leave on close.
  useEffect(() => {
    if (!open || !moduleId) return undefined;
    initRef.current = false;
    modeRef.current = null;
    setInfo(null);
    setRect(null);
    setModeIdx(null);
    setStatus("Showing the camera's full view…");
    setBusy(false);
    setSwitching(false);
    const send = (enabled) => socket.emit("send_command", {
      module_id: moduleId, type: "set_crop_editing",
      params: enabled && modeRef.current != null ? { enabled, mode_index: modeRef.current } : { enabled },
    });
    send(true);
    const keepalive = setInterval(() => send(true), KEEPALIVE_MS);
    return () => {
      clearInterval(keepalive);
      send(false);
    };
  }, [open, moduleId]);

  useEffect(() => {
    if (!moduleId) return undefined;
    const onStatus = (msg) => {
      if (!msg || msg.module_id !== moduleId) return;
      if (msg.type === "crop_editing") {
        if (msg.error) {
          setStatus(msg.error);
          setSwitching(false);
          return;
        }
        if (!msg.enabled) return;
        setInfo((prev) => {
          if (!prev || prev.mode_index !== msg.mode_index || String(prev.limits) !== String(msg.limits)) {
            // A new view on the preview: the new ScalerCrop / mode takes a
            // moment to reach the snapshot.
            setTimeout(() => setSnapshotKey((n) => n + 1), 800);
          }
          return msg;
        });
        setSwitching(false);
        setStatus((st) => (st.startsWith("Switching") ? "" : st));
        if (!initRef.current) {
          // Only the first reply seeds the editor; keepalive replies must
          // not overwrite what the operator is setting.
          initRef.current = true;
          const idx = msg.saved_mode_index ?? msg.mode_index ?? 0;
          modeRef.current = idx;
          setModeIdx(idx);
          setRect(cropRect(msg.crop));
          setAspectKey(ASPECTS.some((a) => a.key === msg.crop?.aspect) ? msg.crop.aspect : "free");
          setScale(Number(msg.output_scale) || 1);
          setFps(Number(msg.fps) || 30);
          setStatus("");
        }
      } else if (msg.type === "camera_crop_updated") {
        setBusy(false);
        if (msg.error) {
          setStatus(msg.error);
          return;
        }
        onClose();
      }
    };
    const onError = (msg) => {
      if (!msg || msg.module_id !== moduleId) return;
      setBusy(false);
      setSwitching(false);
      setStatus(`Failed: ${msg.error ?? "unknown error"}`);
    };
    socket.on("module_status", onStatus);
    socket.on("module_error", onError);
    return () => {
      socket.off("module_status", onStatus);
      socket.off("module_error", onError);
    };
  }, [moduleId, onClose]);

  // Fit the stage (the view at its true aspect) inside the viewer.
  useEffect(() => {
    if (!open) return undefined;
    const el = viewerRef.current;
    if (!el) return undefined;
    const fit = () => {
      const W = el.clientWidth;
      const H = el.clientHeight;
      if (!W || !H) return;
      const w = Math.min(W, H * k);
      setStageSize({ w, h: w / k });
    };
    fit();
    const ro = new ResizeObserver(fit);
    ro.observe(el);
    return () => ro.disconnect();
  }, [open, k]);

  const chooseMode = (idx) => {
    if (client || idx === modeIdx || busy) return;
    modeRef.current = idx;
    setModeIdx(idx);
    const m = sensorModes[idx];
    if (m && fps > m.fps) setFps(Math.floor(m.fps));
    setSwitching(true);
    setStatus(`Switching the preview to mode ${idx}…`);
    socket.emit("send_command", {
      module_id: moduleId, type: "set_crop_editing", params: { enabled: true, mode_index: idx },
    });
  };

  // Drawing happens in fractions of the stage (the preview's view, SL).
  const frac = SL ? toFrac(effRect && !switching ? effRect : SL, SL) : null;
  const setFrac = (f) => {
    if (!SL) return;
    const r = toSensor(f, SL);
    setRect(ML ? intersect(r, ML) ?? null : r);
  };

  const toNorm = (e) => {
    const r = stageRef.current.getBoundingClientRect();
    return { x: clamp01((e.clientX - r.left) / r.width), y: clamp01((e.clientY - r.top) / r.height) };
  };

  // Rect from a fixed anchor corner to the pointer, honouring the ratio.
  const fromAnchor = (a, p) => {
    let w = Math.abs(p.x - a.x);
    let h = Math.abs(p.y - a.y);
    if (ratio) {
      if ((w * k) / ratio >= h) h = (w * k) / ratio;
      else w = (h * ratio) / k;
      const maxW = p.x >= a.x ? 1 - a.x : a.x;
      const maxH = p.y >= a.y ? 1 - a.y : a.y;
      const s = Math.min(1, maxW / (w || 1), maxH / (h || 1));
      w *= s;
      h *= s;
    }
    return { x: p.x >= a.x ? a.x : a.x - w, y: p.y >= a.y ? a.y : a.y - h, width: w, height: h };
  };

  const onPointerDown = (e, handle = null) => {
    if (!info || busy || switching || !frac) return;
    e.preventDefault();
    e.stopPropagation();
    stageRef.current.setPointerCapture?.(e.pointerId);
    const p = toNorm(e);
    const r = frac;
    if (handle) {
      if (CORNERS.includes(handle)) {
        const anchor = { x: handle.includes("w") ? r.x + r.width : r.x, y: handle.includes("n") ? r.y + r.height : r.y };
        dragRef.current = { mode: "corner", anchor };
      } else {
        dragRef.current = { mode: "edge", edge: handle, start: r };
      }
    } else if (!isFull && p.x > r.x && p.x < r.x + r.width && p.y > r.y && p.y < r.y + r.height) {
      dragRef.current = { mode: "move", offset: { x: p.x - r.x, y: p.y - r.y }, start: r };
    } else {
      dragRef.current = { mode: "corner", anchor: p, fresh: true };
    }
  };

  const onPointerMove = (e) => {
    const d = dragRef.current;
    if (!d) return;
    const p = toNorm(e);
    if (d.mode === "corner") {
      const r = fromAnchor(d.anchor, p);
      if (r.width >= MIN && r.height >= MIN) setFrac(r);
    } else if (d.mode === "move") {
      setFrac(fitInside({ ...d.start, x: p.x - d.offset.x, y: p.y - d.offset.y }));
    } else if (d.mode === "edge") {
      const s = d.start;
      const r = { ...s };
      if (d.edge === "w") { r.x = Math.min(p.x, s.x + s.width - MIN); r.width = s.x + s.width - r.x; }
      if (d.edge === "e") { r.width = Math.max(MIN, p.x - s.x); }
      if (d.edge === "n") { r.y = Math.min(p.y, s.y + s.height - MIN); r.height = s.y + s.height - r.y; }
      if (d.edge === "s") { r.height = Math.max(MIN, p.y - s.y); }
      setFrac(fitInside(r));
    }
  };

  const onPointerUp = () => { dragRef.current = null; };

  const chooseAspect = (key) => {
    setAspectKey(key);
    const r = ASPECTS.find((a) => a.key === key)?.ratio;
    if (r && frac) setFrac(refitToRatio(frac, r, k));
  };

  // Typed crop size, in the mode's pixels (= output at 100 %), centred on the crop.
  const setSize = (field, raw) => {
    if (!mode || !effRect) return;
    const v = Number(raw);
    if (!v || v < 16) return;
    const sx = ML[2] / mode.size[0];
    const sy = ML[3] / mode.size[1];
    let w = effRect[2];
    let h = effRect[3];
    if (field === "w") { w = v * sx; if (ratio) h = w / ratio; }
    else { h = v * sy; if (ratio) w = h * ratio; }
    w = Math.min(w, ML[2]);
    h = Math.min(h, ML[3]);
    const cx = effRect[0] + effRect[2] / 2;
    const cy = effRect[1] + effRect[3] / 2;
    const x = Math.min(Math.max(cx - w / 2, ML[0]), ML[0] + ML[2] - w);
    const y = Math.min(Math.max(cy - h / 2, ML[1]), ML[1] + ML[3] - h);
    setRect(intersect([x, y, w, h], ML));
  };

  const align = (ax, ay) => {
    if (!effRect || !ML || isFull) return;
    const [, , w, h] = effRect;
    setRect([Math.round(ML[0] + (ML[2] - w) * ax), Math.round(ML[1] + (ML[3] - h) * ay), w, h]);
  };

  const fullView = () => { setRect(null); setAspectKey("free"); };

  if (!open) return null;

  const native = mode && effRect ? nativeSize(effRect, mode) : null;
  const out = mode && effRect ? outputSize(effRect, mode, scale) : null;
  const capAtOut = out ? capFps(effCaps, out[0], out[1]) : null;
  const maxFps = mode ? Math.min(Math.floor(mode.fps), capAtOut ?? Infinity) : null;
  // Over the mode's maximum or this Pi's per-camera limit: recorded at the
  // limit (the module clamps the same way). The typed value is kept, so a
  // smaller scale or crop gives it back.
  const recFps = maxFps != null && fps > maxFps ? maxFps : fps;
  const fpsNote = !mode || recFps === fps ? null
    : capAtOut != null && capAtOut < Math.floor(mode.fps)
      ? `Clamped to ${recFps} fps: this Pi's per-camera limit at ${out[0]}×${out[1]}. A smaller scale or crop allows more.`
      : `Clamped to ${recFps} fps: mode ${modeIdx}'s maximum.`;
  const extent = sensorExtent(sensorModes, pixelArray);
  const pct = (v) => `${(v * 100).toFixed(3)}%`;
  const handles = ratio ? CORNERS : [...CORNERS, ...EDGES];

  const save = () => {
    if (!mode) return;
    setBusy(true);
    setStatus("Saving… the camera restarts with the new view.");
    socket.emit("send_command", {
      module_id: moduleId,
      type: "set_camera_view",
      params: {
        sensor_mode_index: modeIdx,
        crop_rect: isFull ? null : { x: effRect[0], y: effRect[1], width: effRect[2], height: effRect[3] },
        aspect: aspectKey,
        output_scale: scale,
        fps: recFps,
      },
    });
  };

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal view-editor" onClick={(e) => e.stopPropagation()}>
        <h3>Camera view</h3>
        <p className="modal-subtext">
          Pick a sensor mode, drag on the image (or use the helpers) to crop, scale it down,
          and set the frame rate below. Not available while recording.
        </p>
        <div className="view-editor__content">
          <div className="view-editor__viewer" ref={viewerRef}>
            {SL && frac ? (
              <div
                className="view-editor__stage"
                ref={stageRef}
                style={{ width: stageSize.w, height: stageSize.h }}
                onPointerDown={(e) => onPointerDown(e)}
                onPointerMove={onPointerMove}
                onPointerUp={onPointerUp}
                onPointerCancel={onPointerUp}
              >
                {snapshotUrl && <StreamImage live={false} src={snapshotUrl} alt="Full field of view" />}
                {!isFull && (
                  <div className="view-editor__shade" style={{
                    clipPath: `polygon(0 0, 100% 0, 100% 100%, 0 100%, 0 0, ${pct(frac.x)} ${pct(frac.y)}, ${pct(frac.x)} ${pct(frac.y + frac.height)}, ${pct(frac.x + frac.width)} ${pct(frac.y + frac.height)}, ${pct(frac.x + frac.width)} ${pct(frac.y)}, ${pct(frac.x)} ${pct(frac.y)})`,
                  }} />
                )}
                <div
                  className={`view-editor__rect${isFull ? " view-editor__rect--full" : ""}`}
                  style={{ left: pct(frac.x), top: pct(frac.y), width: pct(frac.width), height: pct(frac.height) }}
                >
                  {handles.map((h) => (
                    <span key={h} className={`view-editor__handle view-editor__handle--${h}`}
                      onPointerDown={(e) => onPointerDown(e, h)} />
                  ))}
                </div>
                {switching && <div className="view-editor__switching">Switching mode…</div>}
              </div>
            ) : (
              <div className="view-editor__waiting">{status || "Waiting for the camera…"}</div>
            )}
          </div>

          <div className="view-editor__sidebar">
            <div className="view-editor__controls">
            <section className="view-editor__group">
              <span className="view-editor__label">1 · Sensor mode</span>
              {client && (
                <div className="sensor-mode-info">Frame sync client: mode and frame rate follow the server.</div>
              )}
              <div className="view-editor__modes" role="radiogroup">
                {sensorModes.map((m) => {
                  const L = m.crop_limits;
                  const box = extent
                    ? { left: pct(L[0] / extent[2]), top: pct(L[1] / extent[3]),
                        width: pct(L[2] / extent[2]), height: pct(L[3] / extent[3]) }
                    : null;
                  return (
                    <button key={m.index} type="button" role="radio" aria-checked={modeIdx === m.index}
                      className={`view-editor__mode${modeIdx === m.index ? " view-editor__mode--active" : ""}`}
                      disabled={client || busy} onClick={() => chooseMode(m.index)}
                      title={m.label}>
                      <span className="view-editor__mode-fov" style={extent ? { aspectRatio: `${extent[2]} / ${extent[3]}` } : undefined}>
                        {box && <span className="view-editor__mode-fov-box" style={box} />}
                      </span>
                      <span className="view-editor__mode-text">
                        <strong>Mode {m.index}</strong>
                        <span>{modeLabel(m)}</span>
                      </span>
                    </button>
                  );
                })}
                {!sensorModes.length && <div className="sensor-mode-info sensor-mode-info--muted">Sensor modes not loaded yet</div>}
              </div>
            </section>

            <section className="view-editor__group">
              <span className="view-editor__label">2 · Crop</span>
              <div className="view-editor__row">
                <button type="button" className={`view-editor__chip${isFull ? " view-editor__chip--active" : ""}`}
                  onClick={fullView} disabled={!mode}>
                  Full view
                </button>
              </div>
              <div className="view-editor__aspects">
                {ASPECTS.map((a) => (
                  <button key={a.key} type="button"
                    className={`view-editor__chip${aspectKey === a.key ? " view-editor__chip--active" : ""}`}
                    onClick={() => chooseAspect(a.key)} disabled={!mode}>
                    {a.label}
                  </button>
                ))}
              </div>
              <div className="view-editor__place">
              {native && (
                <div className="view-editor__size">
                  <input type="number" aria-label="Crop width (mode pixels)" min="16" step="2"
                    key={`w${Math.round(native[0])}`} defaultValue={Math.round(native[0])}
                    onBlur={(e) => setSize("w", e.target.value)}
                    onKeyDown={(e) => { if (e.key === "Enter") setSize("w", e.target.value); }} />
                  <span>×</span>
                  <input type="number" aria-label="Crop height (mode pixels)" min="16" step="2"
                    key={`h${Math.round(native[1])}`} defaultValue={Math.round(native[1])}
                    onBlur={(e) => setSize("h", e.target.value)}
                    onKeyDown={(e) => { if (e.key === "Enter") setSize("h", e.target.value); }} />
                  <span className="view-editor__unit">mode px</span>
                </div>
              )}
              <div className="view-editor__align" aria-label="Align the crop">
                {ALIGN.map(([key, ax, ay]) => (
                  <button key={key} type="button" className="view-editor__chip" title={`Align ${key}`}
                    onClick={() => align(ax, ay)} disabled={!mode || isFull}>
                    {ALIGN_ARROWS[key]}
                  </button>
                ))}
              </div>
              </div>
            </section>

            <section className="view-editor__group">
              <span className="view-editor__label">3 · Output scale</span>
              <div className="view-editor__scales">
                {SCALES.map((s) => (
                  <button key={s} type="button"
                    className={`view-editor__chip${Math.abs(scale - s) < 0.001 ? " view-editor__chip--active" : ""}`}
                    onClick={() => setScale(s)} disabled={!mode}>
                    {s * 100} %
                  </button>
                ))}
              </div>
              <div className="view-editor__size">
                <span className="view-editor__unit">Fit width</span>
                <input type="number" aria-label="Fit width" min="64" step="32" placeholder={native ? String(Math.round(native[0])) : ""}
                  value={fitWidth} onChange={(e) => setFitWidth(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && native && Number(fitWidth) > 0) setScale(Math.min(1, Number(fitWidth) / native[0]));
                  }} />
                <button type="button" className="view-editor__chip"
                  disabled={!native || !(Number(fitWidth) > 0)}
                  onClick={() => setScale(Math.min(1, Number(fitWidth) / native[0]))}>
                  Fit
                </button>
              </div>
            </section>

            {caps?.rate ? (
              <section className="view-editor__group">
                <span className="view-editor__label">Limits on this Pi</span>
                <CameraLimitsChart moduleType={moduleType} caps={caps} currentLabel="This view"
                  width={out?.[0]} height={out?.[1]} fps={recFps} />
              </section>
            ) : null}

            </div>

            <div className="view-editor__footer">
            <div className="view-editor__summary">
              <span className="view-editor__summary-label">Records</span>
              <div className="view-editor__summary-main">
                <span>{out ? `${out[0]} × ${out[1]}` : "–"}</span>
                <span className="view-editor__summary-sep">·</span>
                <input type="number" className="view-editor__fps" aria-label="Frame rate"
                  min="1" max={maxFps ?? undefined} step="1"
                  value={fps} disabled={client || !mode}
                  title={client ? "Frame sync client: follows the server" : ""}
                  onChange={(e) => setFps(Number(e.target.value))} />
                <span>fps</span>
              </div>
              {out && (
                <span className="view-editor__summary-detail">
                  {isFull ? "Full view" : `Crop ${effRect[2]}×${effRect[3]} sensor px`} of mode {modeIdx},
                  {" "}{Math.round(scale * 100)} % of {Math.round(native[0])}×{Math.round(native[1])}
                  {maxFps != null ? ` · up to ${maxFps} fps` : ""}
                </span>
              )}
            </div>
            {fpsNote && <div className="sensor-mode-info">{fpsNote}</div>}

            <div className="view-editor__actions">
              <button className="copy-btn" type="button" onClick={() => setSnapshotKey((n) => n + 1)}>
                Refresh snapshot
              </button>
              <button className="save-button" type="button" onClick={save}
                disabled={!info || !mode || busy || switching}>
                Save view
              </button>
              <button className="copy-btn" type="button" onClick={onClose}>
                Cancel
              </button>
            </div>
            {status && <div className="sensor-mode-info">{status}</div>}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
