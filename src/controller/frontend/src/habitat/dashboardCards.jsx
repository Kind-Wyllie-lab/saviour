// The habitat build's own dashboard cards and ready-made views, picked up by
// the dashboard's card registry (basic/dashboard/registry.js) through the
// virtual:variant-cards alias. Card types are listed in
// src/shared/dashboard_cards.json.
import { isStreamModule } from "/src/basic/utils/moduleStreams";
import { LiveMapCard, LightingCard } from "./components/HabitatDashboardCards/HabitatDashboardCards";

const hasLighting = (moduleList) => moduleList.some((m) => m.type === "dmx_lighting");

// ── Ready-made views ──────────────────────────────────────────────────
const BOX_RE = /^([A-Z])(\d{1,2})$/;
const isCamera = (m) => isStreamModule(m) && !["microphone", "ttl", "rfid"].includes(m.type);

// Box id -> its camera module and its AudioMoth ("<mic module>:<serial>"),
// by the camera's name and the AudioMoth's label (habitat convention).
function boxes(moduleList, audioLevels) {
  const out = {};
  for (const m of moduleList) {
    if (isCamera(m) && BOX_RE.test(m.name ?? "")) (out[m.name] ??= {}).camera ??= m;
  }
  const label = {};
  for (const m of moduleList.filter((x) => x.type === "microphone")) {
    for (const [sn, l] of Object.entries(m.config?.audiomoth_labels ?? {})) label[`${m.id}:${sn}`] = l;
  }
  for (const l of Object.values(audioLevels ?? {})) {
    if (l.label) label[`${l.module_id}:${l.serial}`] = l.label;
  }
  for (const [target, l] of Object.entries(label)) {
    if (BOX_RE.test(l ?? "")) (out[l] ??= {}).moth ??= target;
  }
  return out;
}

// Letters across, numbers down (A1 top left), as on the map and Gates page.
const cellOf = (id) => {
  const [, letter, num] = id.match(BOX_RE);
  return { col: letter.charCodeAt(0) - 65, row: Number(num) - 1 };
};

const GAP = 12;
const MOTH_SHAPE = 5;  // AudioMoth card width / height in the box grid
const MOTH_MIN_H = 50; // a card's minimum height (DraggableTile MIN_H + border)
const STACK_GAP = 6;   // between a box's camera and its AudioMoth
const mothH = (cw) => Math.max(MOTH_MIN_H, cw / MOTH_SHAPE);

const readyViews = [
  {
    key: "habitat-overview",
    name: "Habitat overview",
    isDefault: true,
    widgets: ({ moduleList }) => [
      { id: "widget:live-map", type: "live-map" },
      { id: "widget:health", type: "health" },
      ...(hasLighting(moduleList) ? [{ id: "widget:lighting", type: "lighting" }] : []),
      { id: "widget:module-list", type: "module-list" },
    ],
  },
  {
    key: "habitat-monitor",
    name: "Monitor (every box)",
    widgets: ({ moduleList, audioLevels }) => Object.entries(boxes(moduleList, audioLevels))
      .sort(([a], [b]) => a.localeCompare(b, undefined, { numeric: true }))
      .flatMap(([, b]) => [
        ...(b.camera ? [{ id: `stream:${b.camera.id}`, type: "stream", target: b.camera.id }] : []),
        ...(b.moth ? [{ id: `stream:${b.moth}`, type: "stream", target: b.moth }] : []),
      ]),
    // One cell per box: its camera, its AudioMoth below.
    layout: ({ moduleList, audioLevels, ratioOf }, { width, height }) => {
      const all = boxes(moduleList, audioLevels);
      const ids = Object.keys(all);
      if (!ids.length) return {};
      const cols = Math.max(...ids.map((id) => cellOf(id).col)) + 1;
      const rows = Math.max(...ids.map((id) => cellOf(id).row)) + 1;
      const cellH = (height - GAP * (rows + 1)) / rows;
      const ratio = (ids.map((id) => all[id].camera && ratioOf(`stream:${all[id].camera.id}`))
        .find(Boolean)) || 16 / 9;
      // Widest cell that fits across, and whose camera + AudioMoth fit down
      // (the AudioMoth card no shorter than its minimum).
      const fitsDown = Math.max(
        (cellH - STACK_GAP) / (1 / ratio + 1 / MOTH_SHAPE),
        Math.min((cellH - STACK_GAP - MOTH_MIN_H) * ratio, MOTH_MIN_H * MOTH_SHAPE),
      );
      const cw = Math.max(120, Math.min((width - GAP * (cols + 1)) / cols, fitsDown));
      // Centred across the canvas.
      const x0 = Math.max(0, (width - (cols * cw + (cols - 1) * GAP)) / 2);
      const out = {};
      for (const id of ids) {
        const { col, row } = cellOf(id);
        const x = Math.round(x0 + col * (cw + GAP));
        const y = Math.round(GAP + row * (cellH + GAP));
        const camH = cw / ratio;
        if (all[id].camera) out[`stream:${all[id].camera.id}`] = { x, y, width: Math.round(cw) };
        if (all[id].moth) {
          out[`stream:${all[id].moth}`] = {
            x, y: Math.round(y + (all[id].camera ? camH + STACK_GAP : 0)),
            width: Math.round(cw), height: Math.round(mothH(cw)) - 2,
          };
        }
      }
      return out;
    },
  },
];

export default {
  cards: [
    { type: "live-map", Component: LiveMapCard, place: "main", shape: 0.95, inDefault: () => true },
    { type: "lighting", Component: LightingCard, offer: ({ moduleList }) => hasLighting(moduleList),
      inDefault: ({ moduleList }) => hasLighting(moduleList) },
  ],
  readyViews,
};
