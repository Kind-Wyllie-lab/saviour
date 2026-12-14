import React from "react";
import measured from "@saviour-shared/camera_limits_measured.json";

// Status colours (dataviz reference palette); shape carries the meaning too.
const RESULT = {
  clean: { label: "Recorded clean", color: "#0aac23" },
  drops: { label: "A few frames dropped", color: "#fbb315" },
  slower: { label: "Couldn't keep the rate", color: "#dc3c3d" },
};

const W = 320;
const H = 190;
const M = { l: 44, r: 10, t: 10, b: 26 };
const Y_MAX = 1500;           // 16:9 output height
const Y_TICKS = [[480, "480"], [720, "720"], [1080, "1080"], [1296, "1296"]];

// A WxH output as the height of the 16:9 frame with the same pixel count, so
// a cropped or non-16:9 view sits where its load does.
const eqHeight = (w, h) => Math.sqrt((w * h * 9) / 16);

function Marker({ kind, x, y, size = 5 }) {
  const c = RESULT[kind].color;
  if (kind === "clean") return <circle cx={x} cy={y} r={size} fill={c} />;
  if (kind === "drops") {
    const s = size + 1;
    return <path d={`M${x},${y - s}L${x + s},${y}L${x},${y + s}L${x - s},${y}Z`} fill={c} />;
  }
  const s = size - 0.5;
  return (
    <path d={`M${x - s},${y - s}L${x + s},${y + s}M${x + s},${y - s}L${x - s},${y + s}`}
      stroke={c} strokeWidth="2.5" strokeLinecap="round" />
  );
}

/**
 * Resolution vs frame rate for a camera type with load caps (dual_camera):
 * the cap as a line (any setting on or left of it is allowed), the settings
 * measured on hardware (src/shared/camera_limits_measured.json, also drawn
 * in the docs by tools/plot_camera_limits.py), and this camera's setting.
 */
export default function CameraLimitsChart({ moduleType, caps, width, height, fps, currentLabel = "This camera" }) {
  if (!caps?.rate) return null;
  const maxFps = caps.fps || 60;
  const xMax = maxFps * 1.1;
  const px = (f) => M.l + (f / xMax) * (W - M.l - M.r);
  const py = (h) => H - M.b - (h / Y_MAX) * (H - M.t - M.b);

  // The line: highest 16:9 output allowed at each fps, then the fps cap.
  const hAt = (f) => Math.sqrt((caps.rate * 9) / 16 / f);
  const f0 = (caps.rate * 9) / 16 / (Y_MAX * Y_MAX);
  const pts = [];
  for (let i = 0; i <= 60; i++) {
    const f = f0 + ((maxFps - f0) * i) / 60;
    pts.push([px(f), py(Math.min(Y_MAX, hAt(f)))]);
  }
  const line = `M${pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join("L")}`
    + `L${px(maxFps).toFixed(1)},${py(0)}`;
  const area = `M${px(0)},${py(0)}L${px(0)},${py(Y_MAX)}` + line.replace(/^M/, "L") + "Z";

  const points = measured[moduleType] || [];
  const curH = width && height ? eqHeight(width, height) : null;
  const over = curH && fps && width * height * fps > caps.rate * 1.0001;

  return (
    <figure className="camera-limits-chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img"
        aria-label={`Allowed resolution and frame rate: up to ${(caps.rate / 1e6).toFixed(1)} million pixels a second, at most ${maxFps} fps`}>
        <path d={area} className="camera-limits-chart__allowed" />
        {[0, 10, 20, 30, 40, 50, 60].filter((f) => f <= xMax).map((f) => (
          <g key={f}>
            <line x1={px(f)} x2={px(f)} y1={py(0)} y2={py(Y_MAX)} className="camera-limits-chart__grid" />
            <text x={px(f)} y={H - M.b + 13} className="camera-limits-chart__tick" textAnchor="middle">{f}</text>
          </g>
        ))}
        {Y_TICKS.map(([h, lab]) => (
          <g key={h}>
            <line x1={M.l} x2={W - M.r} y1={py(h)} y2={py(h)} className="camera-limits-chart__grid" />
            <text x={M.l - 5} y={py(h) + 3} className="camera-limits-chart__tick" textAnchor="end">{lab}p</text>
          </g>
        ))}
        <path d={line} className="camera-limits-chart__line" />
        {points.map((p) => (
          <g key={`${p.width}x${p.height}@${p.fps}`}>
            <Marker kind={p.result} x={px(p.fps)} y={py(eqHeight(p.width, p.height))} />
            <circle cx={px(p.fps)} cy={py(eqHeight(p.width, p.height))} r="9" fill="transparent">
              <title>{`${p.width}×${p.height} @ ${p.fps} fps: ${RESULT[p.result].label.toLowerCase()} (${p.note})`}</title>
            </circle>
          </g>
        ))}
        {curH && fps ? (
          <g>
            <circle cx={px(fps)} cy={py(Math.min(curH, Y_MAX))} r="8"
              className={`camera-limits-chart__current${over ? " camera-limits-chart__current--over" : ""}`}>
              <title>{`${currentLabel}: ${width}×${height} @ ${fps} fps`}</title>
            </circle>
          </g>
        ) : null}
        <text x={W - M.r} y={H - 3} className="camera-limits-chart__axis" textAnchor="end">fps</text>
      </svg>
      <figcaption className="camera-limits-chart__legend">
        <span><svg width="14" height="14" aria-hidden="true"><circle cx="7" cy="7" r="5.5" className="camera-limits-chart__current" /></svg>{currentLabel}</span>
        {Object.entries(RESULT).filter(([k]) => points.some((p) => p.result === k)).map(([k, v]) => (
          <span key={k}><svg width="14" height="14" aria-hidden="true"><Marker kind={k} x={7} y={7} size={4} /></svg>{v.label}</span>
        ))}
        <span className="camera-limits-chart__note">Allowed: on or left of the line. Measured with both cameras recording; hover a point for details.</span>
      </figcaption>
    </figure>
  );
}
