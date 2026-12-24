import React, { useState, useMemo, useEffect, useRef } from "react";
import { useSearchParams } from "react-router";
import "./Dashboard.css";

import useModules from "/src/hooks/useModules";
import useDashboardViews from "/src/hooks/useDashboardViews";
import useIsLoggedIn from "/src/hooks/useIsLoggedIn";
import AudioMothStreamCard from "/src/basic/components/AudioMothStreamCard/AudioMothStreamCard";
import useAudioLevels from "/src/hooks/useAudioLevels";
import FitStreamCard from "/src/basic/components/FitStreamCard/FitStreamCard";
import MJPEGStreamCard from "/src/basic/components/MJPEGStreamCard/MJPEGStreamCard";
import { GRID } from "/src/basic/components/DraggableTile/snap";
import DraggableTile from "/src/basic/components/DraggableTile/DraggableTile";
import { CARDS, CARD_BY_TYPE, READY_VIEWS } from "/src/basic/dashboard/registry";
import { isSoundModule } from "/src/basic/dashboard/cards";
import SoundPlayWidget from "/src/basic/components/SoundPlayWidget/SoundPlayWidget";
import StreamGroupCard from "/src/basic/components/StreamGroupCard/StreamGroupCard";
import { groupColumns, groupStretches } from "/src/basic/components/StreamGroupCard/groupLayout";
import { autoArrange } from "./autoArrange";
import { streamInfo, isStreamModule } from "/src/basic/utils/moduleStreams";

// MJPEG stream port by module type

// Below this width (phones, narrow tablets) the dashboard is a simple stack;
// above it, the customisable canvas. Was 1280, which put a 1280x720 laptop
// on the stack (3 stream columns over full-width status cards).
const COMPACT_BREAKPOINT = 760;

// Free drag/resize canvas of tiles. On the wide layout the dashboard is a
// canvas of "widgets" — camera/sensor streams plus status widgets (health
// summary, module list) — arranged into named "Saved Views" persisted on the
// controller (see useDashboardViews). The compact layout keeps the simple
// stacked view.
const ARRANGE_GAP = 12;
const DEFAULT_TILE_W = 440;
const TILE_CHROME_PX = 2;  // tile border: grip and card header overlay the content (shown on hover)
// The default ("unsaved") layout puts the status widgets in a fixed-width
// right-hand column, same width for both, with the streams filling the rest —
// mirroring the old fixed dashboard. Both start content-sized (no dead space);
// a manual resize turns a widget into a fixed-height scrolling box.
const PANEL_COL_W = 360;
const PANEL_H_ESTIMATE = 210; // fallback until a widget reports its real height
// A content-sized panel (health summary, module list, …) is capped to
// whatever room is actually left below it on THIS screen, never sillier-tall
// than this even with room to spare — a small laptop gets a short, scrolling
// box instead of a widget that pushes the rest of the canvas off-screen.
const PANEL_MAX_H_CAP = 480;
const PANEL_MIN_H = 160;
const TILE_GRIP_PX = 2;       // tile border: the drag grip overlays the body, shown on hover
const STREAM_TILE_CHROME = 2;  // tile border: grip and stream header overlay the picture

// Default arrangement of stream cards of mixed shapes (16:9 cameras, 4:1
// AudioMoth plots): for each column count, every card takes the column
// width and drops into the shortest column (masonry), the width shrinking
// until the tallest column fits boxH. Keeps the column count giving the
// widest cards. Returns {w, pos: [{x, y}]} or null.
function packStreams(boxW, boxH, shapes) {
  const n = shapes.length;
  if (!boxW || !boxH || n < 1) return null;
  const place = (cols, w) => {
    const heights = new Array(cols).fill(0);
    const pos = shapes.map((r) => {
      const c = heights.indexOf(Math.min(...heights));
      const p = { x: c * (w + 2 + ARRANGE_GAP), y: heights[c] };
      heights[c] += w / r + STREAM_TILE_CHROME + ARRANGE_GAP;
      return p;
    });
    return { pos, tallest: Math.max(...heights) - ARRANGE_GAP };
  };
  let best = null;
  for (let cols = 1; cols <= n; cols++) {
    let w = (boxW - ARRANGE_GAP * (cols - 1) - 2 * cols) / cols;
    if (w < 120) break;
    for (let i = 0; i < 12; i++) {           // shrink until it fits
      const { tallest } = place(cols, w);
      if (tallest <= boxH) break;
      w *= Math.max(0.5, (boxH - 40) / tallest);
    }
    const res = place(cols, w);
    if (res.tallest <= boxH + 1 && (!best || w > best.w)) best = { w, pos: res.pos };
  }
  return best ? { w: Math.floor(best.w), pos: best.pos } : null;
}

const LS_VIEW = "saviour_dashboard_view";       // last-selected view id (per browser)
const LS_LEGACY_LAYOUT = "saviour_dashboard_layout"; // dead Phase 1 key — cleared on mount
const LS_FIT = "saviour_dashboard_fit";               // "1" = scale the view to fit (per browser)
const HISTORY_MAX = 50;
const HISTORY_SETTLE_MS = 350; // a drag's many steps count as one change

const SYNTHETIC = "__unsaved__";
// Ready-made view for a module group: "__group__:<group>" (never saved).
const GROUP_PREFIX = "__group__:";
const groupOfViewId = (id) => (id?.startsWith(GROUP_PREFIX) ? id.slice(GROUP_PREFIX.length) : "");
// The variant's ready-made views (registry.js): "__ready__:<key>".
const READY_PREFIX = "__ready__:";
const readyOfViewId = (id) => (id?.startsWith(READY_PREFIX)
  ? READY_VIEWS.find((v) => v.key === id.slice(READY_PREFIX.length)) ?? null : null);
const READY_DEFAULT = READY_VIEWS.find((v) => v.isDefault);
// A card from the registry, as a widget.
const cardWidget = (c) => ({ id: `widget:${c.type}`, type: c.type });

function readLS(key, fallback) {
  try {
    const v = localStorage.getItem(key);
    return v == null ? fallback : v;
  } catch {
    return fallback;
  }
}
function writeLS(key, value) {
  try { localStorage.setItem(key, value); } catch { /* storage unavailable */ }
}

function useIsCompact() {
  const [isCompact, setIsCompact] = useState(
    () => window.innerWidth <= COMPACT_BREAKPOINT
  );
  useEffect(() => {
    const mq = window.matchMedia(`(max-width: ${COMPACT_BREAKPOINT}px)`);
    const handler = (e) => setIsCompact(e.matches);
    mq.addEventListener("change", handler);
    return () => mq.removeEventListener("change", handler);
  }, []);
  return isCompact;
}

// Tracks an element's content-box size. Callback ref so it reattaches when
// the wide/compact layouts swap which element exists.
function useElementSize() {
  const [node, setNode] = useState(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  useEffect(() => {
    if (!node) return;
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setSize({ width, height });
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [node]);
  return [setNode, size, node];
}



// The default widget set for a fresh / unsaved view: every module stream
// (cameras first), the two status widgets, and a play widget per sound module.
// A microphone module's AudioMoths, as dashboard cards show them (one card
// each; the module itself has no card): the ones reporting levels now, else
// the named ones; sorted by label.
// Modules whose monitor is drawn at the card's size (any card shape).
const isFitStream = (m) => m?.type === "ttl";

// A stream group card (src/shared/dashboard_cards.json group_cards): several
// stream/sound cards shown together and moved as one.
const GROUP_TYPE = "stream-group";
const memberId = (m) => `${m.type === "sound" ? "sound" : "stream"}:${m.target}`;
// Every card id on the view, a group's members included (so the catalog and
// "Point at…" don't offer a card that's already inside a group).
const presentIds = (widgets) => new Set(widgets.flatMap((w) =>
  w.type === GROUP_TYPE ? (w.members ?? []).map(memberId) : [w.id]));
const isMothTarget = (t) => String(t).includes(":");
// Width / height of a group, roughly: its member shape across its columns.
// A group is always as tall as its members at its width (each at its own
// shape, so they stay equal widths): its corner drag sets the width only.
const widthOnly = (patch) => {
  const out = { ...patch };
  delete out.height;
  return out;
};
// A group's height at a width, roughly (header, rows of members, gaps).
const groupHeight = (w, width) => {
  const n = Math.max(1, w.members?.length ?? 1);
  const cols = groupColumns(w);
  const rows = Math.ceil(n / cols);
  const each = (w.members ?? []).every((m) => isMothTarget(m.target)) ? 4 : 16 / 9;
  const cellW = (width - (cols - 1) * 3) / cols;
  return 26 + rows * Math.round(cellW / each) + (rows - 1) * 3;
};
const groupShape = (w) => {
  const n = Math.max(1, w.members?.length ?? 1);
  const cols = groupColumns(w);
  const rows = Math.ceil(n / cols);
  const each = (w.members ?? []).every((m) => isMothTarget(m.target)) ? 4 : 16 / 9;
  return (cols * each) / rows;
};

function mothSerials(m, levels) {
  const names = m.config?.audiomoth_labels ?? {};
  const live = Object.values(levels ?? {}).filter((l) => l.module_id === m.id).map((l) => l.serial);
  const serials = live.length ? live : Object.keys(names);
  return [...new Set(serials)].sort((a, b) =>
    String(names[a] || a).localeCompare(String(names[b] || b), undefined, { numeric: true }));
}

// In a group's ready-made view: modules of that group, and an AudioMoth
// whose module or label names it (habitat: label = box). The status cards
// come along; the module list shows the group only.
function inGroup(m, group) { return !group || m.group === group; }
function defaultWidgets(modules, levels, group = "") {
  const mothIn = (m, sn) => !group || m.group === group
    || m.config?.audiomoth_labels?.[sn] === group;
  const streams = modules
    .filter((m) => m.type === "microphone" || inGroup(m, group))
    .filter(isStreamModule)
    .slice()
    .sort((a, b) => {
      const ac = a.type?.includes("camera") ? 0 : 1;
      const bc = b.type?.includes("camera") ? 0 : 1;
      return ac - bc;
    })
    .flatMap((m) => (m.type === "microphone"
      ? mothSerials(m, levels).filter((sn) => mothIn(m, sn)).map((sn) => ({ id: `stream:${m.id}:${sn}`, type: "stream", target: `${m.id}:${sn}` }))
      : [{ id: `stream:${m.id}`, type: "stream", target: m.id }]));
  const sounds = modules.filter(isSoundModule).filter((m) => inGroup(m, group))
    .map((m) => ({ id: `sound:${m.id}`, type: "sound", target: m.id }));
  return [
    ...streams,
    ...CARDS.filter((c) => c.inDefault?.({ moduleList: modules })).map(cardWidget),
    ...sounds,
  ];
}

function Dashboard() {
  const { moduleList } = useModules();
  const audioLevels = useAudioLevels();
  const loggedIn = useIsLoggedIn();
  const {
    views, defaultId, loaded, lastSaved, error, clearError,
    saveView, deleteView, setDefaultView,
  } = useDashboardViews();

  const isCompact = useIsCompact();
  const [canvasRef, canvasSize, canvasNode] = useElementSize();
  const [ratios, setRatios] = useState({});
  const noteRatio = (id) => (r) => {
    setRatios((p) => (p[id] === r ? p : { ...p, [id]: r }));
  };
  // Rendered height of each content-sized ("both", not yet resized) widget,
  // so the default layout can stack the right-hand column tightly.
  const [autoHeights, setAutoHeights] = useState({});
  const noteAutoHeight = (id) => (px) =>
    setAutoHeights((p) => (Math.abs((p[id] || 0) - px) < 2 ? p : { ...p, [id]: px }));

  // Stacking order for overlapping tiles — the last one interacted with wins.
  // Kept as an id list (bounded by widget count) so z-index values stay small
  // and never approach modal/overlay ranges. Session-only (not persisted).
  const [zOrder, setZOrder] = useState([]);
  // Snap guide lines while a tile is moved or resized ({v: [x], h: [y]}).
  const [guides, setGuides] = useState(null);
  const bringToFront = (id) =>
    setZOrder((o) => (o[o.length - 1] === id ? o : [...o.filter((x) => x !== id), id]));

  // Wall display (?view=<id or name>&kiosk=1&fit=1&cycle=<s>): one view,
  // no sidebar or toolbar, scaled to fit, optionally cycling views.
  const [params, setParams] = useSearchParams();
  const kiosk = params.get("kiosk") === "1";
  const cycleS = Math.max(0, Number(params.get("cycle")) || 0);
  const [fitPref, setFitPref] = useState(() => readLS(LS_FIT, "") === "1");
  const fit = params.get("fit") === "1" || (params.get("fit") !== "0" && fitPref);

  // Arrange mode: views are locked (no drag, resize, ✕) until "Arrange",
  // so a stray drag mid-experiment can't move a saved, auto-saving view.
  const [arranging, setArranging] = useState(false);
  // Cards picked (shift-click while arranging) for "Group".
  const [selected, setSelected] = useState(() => new Set());
  useEffect(() => { if (!arranging) setSelected(new Set()); }, [arranging]);

  const [activeViewId, setActiveViewId] = useState(() => readLS(LS_VIEW, ""));
  // The view menu (switch view, fit to screen, wall link) at rest.
  const [viewMenuOpen, setViewMenuOpen] = useState(false);
  const viewMenuRef = useRef(null);
  useEffect(() => {
    if (!viewMenuOpen) return undefined;
    const away = (e) => { if (!viewMenuRef.current?.contains(e.target)) setViewMenuOpen(false); };
    const esc = (e) => { if (e.key === "Escape") setViewMenuOpen(false); };
    document.addEventListener("pointerdown", away);
    document.addEventListener("keydown", esc);
    return () => { document.removeEventListener("pointerdown", away); document.removeEventListener("keydown", esc); };
  }, [viewMenuOpen]);
  // Working copy of the active view. `id: null` == an unsaved bootstrap view
  // whose widget list is derived live from the connected modules.
  const [draft, setDraft] = useState({
    id: null, name: "", group: "", widgets: [], layout: {},
  });

  // Drop the dead Phase 1 per-browser layout key so it can't resurface.
  useEffect(() => {
    try { localStorage.removeItem(LS_LEGACY_LAYOUT); } catch { /* ignore */ }
  }, []);

  // Keep activeViewId pointing at something real. SYNTHETIC is an explicit,
  // always-valid choice (the auto "Default layout"); "" is "not chosen yet"
  // and resolves to the server default view, else the first, else SYNTHETIC.
  useEffect(() => {
    if (!loaded) return;
    if (activeViewId === SYNTHETIC) return;
    if (groupOfViewId(activeViewId) || readyOfViewId(activeViewId)) return;
    if (activeViewId && views.some((v) => v.id === activeViewId)) return;
    const fallback =
      defaultId && views.some((v) => v.id === defaultId)
        ? defaultId
        : views[0]?.id || (READY_DEFAULT ? READY_PREFIX + READY_DEFAULT.key : SYNTHETIC);
    if (fallback !== activeViewId) {
      setActiveViewId(fallback);
      writeLS(LS_VIEW, fallback);
    }
  }, [loaded, views, defaultId, activeViewId]);

  useEffect(() => { setArranging(false); }, [activeViewId]);

  // ?view= picks a view by id or name (not remembered as this browser's
  // choice); ?cycle=N steps through the saved views every N seconds.
  const groups = useMemo(
    () => [...new Set(moduleList.map((m) => m.group).filter(Boolean))].sort(),
    [moduleList]
  );
  const urlView = params.get("view");
  useEffect(() => {
    if (!loaded || !urlView) return;
    const v = views.find((x) => x.id === urlView)
      ?? views.find((x) => x.name.toLowerCase() === urlView.toLowerCase());
    const g = !v && groups.find((x) => [x, `group ${x}`, GROUP_PREFIX + x]
      .some((n) => n.toLowerCase() === urlView.toLowerCase()));
    const r = !v && !g && READY_VIEWS.find((x) => [x.key, x.name]
      .some((n) => n.toLowerCase() === urlView.toLowerCase()));
    const id = v ? v.id : g ? GROUP_PREFIX + g : r ? READY_PREFIX + r.key : null;
    if (id && id !== activeViewId) setActiveViewId(id);
  }, [loaded, urlView, views, groups]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!cycleS || views.length < 2) return undefined;
    const t = setInterval(() => {
      setActiveViewId((cur) => {
        const i = views.findIndex((v) => v.id === cur);
        return views[(i + 1) % views.length].id;
      });
    }, cycleS * 1000);
    return () => clearInterval(t);
  }, [cycleS, views]);
  useEffect(() => {
    document.body.classList.toggle("saviour-kiosk", kiosk);
    return () => document.body.classList.remove("saviour-kiosk");
  }, [kiosk]);

  // Load the draft from the selected view. Keyed on the id (not the view
  // object) so a background broadcast doesn't stomp an in-progress drag.
  const viewsRef = useRef(views);
  viewsRef.current = views;
  const draftLoadedRef = useRef(false);
  useEffect(() => {
    const v = viewsRef.current.find((x) => x.id === activeViewId);
    draftLoadedRef.current = false;
    if (v) {
      setDraft({
        id: v.id,
        name: v.name,
        group: "",
        widgets: Array.isArray(v.widgets) ? v.widgets : [],
        layout: v.layout && typeof v.layout === "object" ? v.layout : {},
      });
    } else {
      // The unsaved "default" view is never persisted — always recompute it
      // fresh (fitted stream grid + right-hand status column) so a refresh
      // lands on the default (Auto arrange) layout.
      setDraft({
        id: null, name: "", group: groupOfViewId(activeViewId),
        ready: readyOfViewId(activeViewId)?.key ?? "", widgets: [], layout: {},
      });
    }
    const t = setTimeout(() => { draftLoadedRef.current = true; }, 0);
    return () => clearTimeout(t);
  }, [activeViewId, loaded]);

  // Adopt a freshly *created* view (New / Save as / Duplicate). Those set
  // pendingCreateRef right before calling saveView; an ordinary save ack (a
  // drag auto-save, or the flush in pickView) must NOT move the selection —
  // otherwise switching to "Default layout" gets yanked back to the view its
  // own flush-save just re-acked.
  const pendingCreateRef = useRef(false);
  const adoptedAtRef = useRef(0);
  useEffect(() => {
    if (!lastSaved?.id || adoptedAtRef.current === lastSaved._at) return;
    if (!pendingCreateRef.current) { adoptedAtRef.current = lastSaved._at; return; }
    if (!views.some((v) => v.id === lastSaved.id)) return; // wait for the broadcast
    adoptedAtRef.current = lastSaved._at;
    pendingCreateRef.current = false;
    setActiveViewId(lastSaved.id);
    writeLS(LS_VIEW, lastSaved.id);
  }, [lastSaved, views]);

  const groupModules = useMemo(
    () => (draft.group ? moduleList.filter((m) => inGroup(m, draft.group)
      || (m.type === "microphone" && mothSerials(m, audioLevels)
        .some((sn) => m.config?.audiomoth_labels?.[sn] === draft.group))) : moduleList),
    [moduleList, draft.group, audioLevels]
  );

  // The widgets actually on the canvas: an explicit list for a saved view,
  // derived live from the modules for the unsaved bootstrap view.
  const widgets = useMemo(
    () => {
      if (draft.id) return draft.widgets;
      const ready = draft.ready && READY_VIEWS.find((v) => v.key === draft.ready);
      if (ready) return ready.widgets({ moduleList, audioLevels });
      return defaultWidgets(moduleList, audioLevels, draft.group);
    },
    [draft.id, draft.widgets, draft.group, draft.ready, moduleList, audioLevels]
  );

  // Effective geometry per widget: an explicitly-placed {x,y,width,height?}
  // from the view wins; anything unplaced falls back to the auto arrangement —
  // status widgets in a fixed-width right-hand column, streams sized by a
  // fitted grid to fill the space to their left. This is also exactly what
  // what a view with no placements gets (Auto arrange, autoArrange.js).
  // Each main card's shape (width / height): an AudioMoth card
  // ("stream:<module>:<serial>") is 4:1 until resized, a camera its measured
  // ratio, a group from its members.
  const shapeOf = React.useCallback((w) => (w.type === GROUP_TYPE ? groupShape(w)
    : CARD_BY_TYPE[w.type]?.place === "main" ? CARD_BY_TYPE[w.type].shape || 1
    : String(w.target).includes(":") ? 4
    : isFitStream(moduleList.find((m) => m.id === w.target)) ? 5 / 2
    : ratios[w.id] || Object.values(ratios)[0] || 16 / 9), [moduleList, ratios]);
  const isMainWidget = (w) => w.type === "stream" || w.type === GROUP_TYPE
    || CARD_BY_TYPE[w.type]?.place === "main";
  const effectiveLayout = useMemo(() => {
    const canvasW = canvasSize.width || 1200;
    const canvasH = canvasSize.height || 800;
    const out = {};

    // "main" cards (registry place: "main", e.g. a map) pack with the streams.
    const isMain = (w) => w.type === "stream" || w.type === GROUP_TYPE
      || CARD_BY_TYPE[w.type]?.place === "main";
    const streams = widgets.filter(isMain);
    const panels = widgets.filter((w) => !isMain(w));

    // The status column narrows on a small screen (down to 260 px) so the
    // streams keep most of the width; 360 px from a ~1200 px canvas up.
    const panelW = Math.round(Math.min(PANEL_COL_W, Math.max(260, canvasW * 0.3)));
    const rightX = Math.max(280, canvasW - panelW - ARRANGE_GAP);
    const leftW = Math.max(260, rightX - ARRANGE_GAP);

    // Streams: fitted grid filling the left region; a fixed flow only as a
    // fallback before the canvas has been measured.
    // Each card's shape: an AudioMoth card ("stream:<module>:<serial>") is
    // 4:1 until resized, a camera its measured ratio.
    const fit = streams.length
      ? packStreams(leftW - 2, canvasH - 4, streams.map(shapeOf))
      : null;
    const flowPerRow = Math.max(
      1, Math.floor((leftW + ARRANGE_GAP) / (DEFAULT_TILE_W + ARRANGE_GAP))
    );
    const flowRowH =
      Math.round(DEFAULT_TILE_W / (16 / 9)) + TILE_CHROME_PX + ARRANGE_GAP;
    // A ready-made view may place its cards itself (e.g. by box).
    const ready = !draft.id && draft.ready && READY_VIEWS.find((v) => v.key === draft.ready);
    const readyLayout = ready?.layout?.({ moduleList, audioLevels, ratioOf: (id) => ratios[id] },
      { width: canvasW, height: canvasH }, widgets) ?? {};
    // Nothing placed by hand or by the view: the Auto arrange layout (as
    // the button makes it, from the cards' reported content heights).
    if (canvasSize.width && !Object.keys(draft.layout).length && !Object.keys(readyLayout).length) {
      return autoArrange({
        mains: streams.map((w) => ({ id: w.id, shape: shapeOf(w) })),
        panels: panels.map((w) => ({ id: w.id, type: w.type, h: autoHeights[w.id] ?? PANEL_H_ESTIMATE })),
        box: { w: canvasW, h: canvasH }, gap: ARRANGE_GAP, grip: TILE_GRIP_PX, chrome: STREAM_TILE_CHROME,
        panelW: PANEL_COL_W, panelCapH: PANEL_MAX_H_CAP,
      });
    }
    streams.forEach((w, i) => {
      if (draft.layout[w.id]) { out[w.id] = draft.layout[w.id]; return; }
      if (readyLayout[w.id]) { out[w.id] = readyLayout[w.id]; return; }
      out[w.id] = fit
        ? { x: Math.round(fit.pos[i].x), y: Math.round(fit.pos[i].y), width: fit.w }
        : {
            x: (i % flowPerRow) * (DEFAULT_TILE_W + ARRANGE_GAP),
            y: Math.floor(i / flowPerRow) * flowRowH,
            width: DEFAULT_TILE_W,
          };
      // A main card fills its slot (its content sizes to the card).
      const card = CARD_BY_TYPE[w.type];
      if (card) out[w.id].height = Math.round(out[w.id].width / (card.shape || 1));
    });

    // Status widgets: fixed-width right column, stacked by their measured
    // heights (grip strip included) so there's no gap between them.
    let y = ARRANGE_GAP;
    panels.forEach((w) => {
      if (draft.layout[w.id]) { out[w.id] = draft.layout[w.id]; return; }
      if (readyLayout[w.id]) { out[w.id] = readyLayout[w.id]; return; }
      const roomBelow = canvasH - y - ARRANGE_GAP - TILE_GRIP_PX;
      const maxHeight = Math.min(PANEL_MAX_H_CAP, Math.max(PANEL_MIN_H, roomBelow));
      out[w.id] = { x: rightX, y, width: panelW, maxHeight }; // content-sized, capped
      y += TILE_GRIP_PX + (autoHeights[w.id] ?? PANEL_H_ESTIMATE) + ARRANGE_GAP;
    });

    return out;
  }, [widgets, draft.layout, draft.id, draft.ready, canvasSize.width, canvasSize.height, autoHeights, ratios, moduleList, audioLevels, shapeOf]);

  // Refs so the debounced auto-save closure always sees current values
  // without re-arming on every render.
  const draftRef = useRef(draft); draftRef.current = draft;
  const widgetsRef = useRef(widgets); widgetsRef.current = widgets;

  // ── Undo / redo (while arranging) ────────────────────────────────────
  // Snapshots of {widgets, layout}; a change is recorded once it settles
  // (HISTORY_SETTLE_MS), so one drag is one step. Cleared on view switch.
  const hist = useRef({ past: [], future: [], cur: null, applying: false, reset: true, timer: 0 });
  const [, setHistTick] = useState(0);
  const snapOf = (d) => ({ widgets: d.widgets, layout: d.layout });
  const sameSnap = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  // History covers one Arrange session: starts from the view as it stands.
  useEffect(() => {
    const h = hist.current;
    clearTimeout(h.timer);
    h.past = []; h.future = []; h.cur = snapOf(draftRef.current); h.reset = false;
    setHistTick((n) => n + 1);
  }, [arranging, activeViewId]);
  const commitHistory = () => {
    const h = hist.current;
    clearTimeout(h.timer);
    const now = snapOf(draftRef.current);
    if (h.cur && !sameSnap(h.cur, now)) {
      h.past = [...h.past, h.cur].slice(-HISTORY_MAX);
      h.future = [];
      setHistTick((n) => n + 1);
    }
    h.cur = now;
  };
  useEffect(() => {
    const h = hist.current;
    if (h.reset || !h.cur) {
      h.reset = false; h.past = []; h.future = []; h.cur = snapOf(draft);
      setHistTick((n) => n + 1);
      return;
    }
    if (h.applying) { h.applying = false; return; }
    clearTimeout(h.timer);
    h.timer = setTimeout(commitHistory, HISTORY_SETTLE_MS);
  }, [draft]); // eslint-disable-line react-hooks/exhaustive-deps
  const stepHistory = (back) => {
    commitHistory();
    const h = hist.current;
    const from = back ? h.past : h.future;
    if (!from.length) return;
    const target = from[from.length - 1];
    if (back) { h.past = h.past.slice(0, -1); h.future = [...h.future, h.cur]; }
    else { h.future = h.future.slice(0, -1); h.past = [...h.past, h.cur]; }
    h.cur = target;
    h.applying = true;
    setDraft((d) => ({ ...d, widgets: target.widgets, layout: target.layout }));
    setHistTick((n) => n + 1);
  };
  const canUndo = hist.current.past.length > 0
    || (hist.current.cur && !sameSnap(hist.current.cur, snapOf(draft)));
  const canRedo = hist.current.future.length > 0;
  useEffect(() => {
    if (!arranging) return undefined;
    const onKey = (e) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      if (e.target.closest?.("input, textarea, select, [contenteditable]")) return;
      const k = e.key.toLowerCase();
      if (k === "z" || k === "y") {
        e.preventDefault();
        stepHistory(k === "z" && !e.shiftKey);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }); // re-bound each render: stepHistory reads the latest refs
  const effLayoutRef = useRef(effectiveLayout); effLayoutRef.current = effectiveLayout;

  const materialisedLayout = () => {
    const out = {};
    widgetsRef.current.forEach((w) => {
      const entry =
        draftRef.current.layout[w.id] ||
        effLayoutRef.current[w.id] ||
        { x: 0, y: 0, width: DEFAULT_TILE_W };
      // maxHeight is a derived, this-screen-only cap (see effectiveLayout) —
      // never persist it, so a view saved on a small screen doesn't stay
      // capped short when reopened on a bigger one.
      const { maxHeight: _mh, ...persisted } = entry;
      out[w.id] = persisted;
    });
    return out;
  };
  const cleanWidget = ({ id, type, target, members, cols, title }) =>
    type === "stream" || type === "sound" ? { id, type, target }
      : type === GROUP_TYPE ? { id, type, members: members.map(({ type: t, target: g }) => ({ type: t, target: g })),
        cols: cols || 0, ...(title ? { title } : {}) }
        : { id, type };
  const cleanWidgets = () => widgetsRef.current.map(cleanWidget);
  const viewPayload = (over = {}) => {
    const d = draftRef.current;
    return {
      ...(d.id ? { id: d.id } : {}),
      name: d.name,
      group: d.group || "",
      widgets: cleanWidgets(),
      layout: materialisedLayout(),
      ...over,
    };
  };

  // Auto-save edits to a saved view when logged in. The unsaved bootstrap
  // view (no id) and guests persist nothing — an explicit "Save as view".
  const [pendingSave, setPendingSave] = useState(false);
  useEffect(() => {
    if (!draftLoadedRef.current) return;
    if (!loggedIn || !draftRef.current.id) return;
    setPendingSave(true);
    const t = setTimeout(() => saveView(viewPayload()), 700);
    return () => clearTimeout(t);
  }, [draft, loggedIn, saveView]); // eslint-disable-line react-hooks/exhaustive-deps
  // A save ack (lastSaved changes on every persisted write) clears the flag.
  useEffect(() => { setPendingSave(false); }, [lastSaved]);

  // ── draft mutations ──────────────────────────────────────────────────
  const updateTile = (id, patch) => setDraft((d) => ({
    ...d,
    layout: {
      ...d.layout,
      [id]: {
        ...(d.layout[id] || effLayoutRef.current[id] || { x: 0, y: 0, width: DEFAULT_TILE_W }),
        ...patch,
      },
    },
  }));
  const removeWidget = (id) => setDraft((d) => {
    const layout = { ...d.layout };
    delete layout[id];
    return { ...d, widgets: d.widgets.filter((w) => w.id !== id), layout };
  });
  // Cards whose module isn't on the rig (a swapped Pi comes back with a new
  // id): listed in a banner, removable at once or re-pointed one by one.
  const moduleIdOf = (w) => String(w.target ?? "").split(":")[0];
  const missingWidgets = draft.id && moduleList.length
    ? widgets.filter((w) => (w.type === "stream" || w.type === "sound")
      && !moduleList.some((m) => m.id === moduleIdOf(w)))
    : [];
  const removeMissing = () => {
    setArranging(true);
    setDraft((d) => {
      const gone = new Set(missingWidgets.map((w) => w.id));
      const layout = Object.fromEntries(Object.entries(d.layout).filter(([k]) => !gone.has(k)));
      return { ...d, widgets: d.widgets.filter((w) => !gone.has(w.id)), layout };
    });
  };
  // What a missing card can be pointed at instead: modules (and AudioMoths)
  // of its kind not already on the view.
  const retargetOptions = (w) => {
    const present = presentIds(widgets);
    if (w.type === "sound") {
      return moduleList.filter(isSoundModule)
        .filter((m) => !present.has(`sound:${m.id}`))
        .map((m) => ({ target: m.id, label: m.name || m.id }));
    }
    return moduleList.filter(isStreamModule).flatMap((m) => (m.type === "microphone"
      ? mothSerials(m, audioLevels).map((sn) => ({
        target: `${m.id}:${sn}`,
        label: `${m.config?.audiomoth_labels?.[sn] || sn} · ${m.name || m.id} (AudioMoth)` }))
      : [{ target: m.id, label: streamInfo(m).label }]))
      .filter((o) => !present.has(`stream:${o.target}`))
      // Same kind only: an AudioMoth card to an AudioMoth, a stream to a stream.
      .filter((o) => o.target.includes(":") === String(w.target).includes(":"));
  };
  const retarget = (w, target) => {
    const id = `${w.type === "sound" ? "sound" : "stream"}:${target}`;
    setDraft((d) => {
      const layout = { ...d.layout };
      const old = layout[w.id];
      delete layout[w.id];
      if (old) {
        // A camera keeps its own shape: drop a height set for another card.
        const mod = moduleList.find((m) => m.id === target.split(":")[0]);
        const free = target.includes(":") || isFitStream(mod) || w.type === "sound";
        const { height: _h, ...rest } = old;
        layout[id] = free ? old : rest;
      }
      return { ...d, widgets: d.widgets.map((x) => (x.id === w.id ? { ...x, id, target } : x)), layout };
    });
  };

  // ── stream groups ──────────────────────────────────────────────────
  // A grouping edit on the unsaved Default layout saves it as a view first
  // (as adding a card does).
  const editView = (mutate) => {
    if (draftRef.current.id) { setDraft((d) => mutate(d)); return; }
    const name = window.prompt("Grouping saves this layout as a view. Name it:", "Overview");
    if (!name || !name.trim()) return;
    const next = mutate({ ...draftRef.current, widgets: cleanWidgets(), layout: materialisedLayout() });
    pendingCreateRef.current = true;
    const layout = {};
    for (const [k, g] of Object.entries(next.layout)) {
      layout[k] = { ...g };
      delete layout[k].maxHeight; // this screen's cap only (see materialisedLayout)
    }
    saveView(viewPayload({ id: undefined, name: name.trim(), widgets: next.widgets.map(cleanWidget), layout }));
  };
  const geomOf = (d, id) => d.layout[id] || effLayoutRef.current[id] || { x: 0, y: 0, width: DEFAULT_TILE_W };
  const isGroupable = (w) => w && (w.type === "stream" || w.type === "sound");
  const toggleSelected = (id) => setSelected((cur) => {
    const next = new Set(cur);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  // Group cards already on the view: the group takes their place (the box
  // around them, top-left first), its columns from the cards in the top row.
  const groupCards = (ids, extraMembers = [], fallbackSlot = null) => editView((d) => {
    const picked = d.widgets.filter((w) => ids.includes(w.id) && isGroupable(w));
    const geoms = picked.map((w) => ({ w, g: geomOf(d, w.id) }))
      .sort((a, b) => (a.g.y - b.g.y) || (a.g.x - b.g.x));
    const members = [...geoms.map(({ w }) => ({ type: w.type, target: w.target })), ...extraMembers];
    if (members.length < 2) return d;
    let slot = fallbackSlot ?? { x: 24, y: 24, width: DEFAULT_TILE_W };
    let cols = 0;
    if (geoms.length) {
      const x0 = Math.min(...geoms.map(({ g }) => g.x));
      const y0 = Math.min(...geoms.map(({ g }) => g.y));
      const x1 = Math.max(...geoms.map(({ g }) => g.x + (g.width || DEFAULT_TILE_W)));
      slot = { x: x0, y: y0, width: Math.max(DEFAULT_TILE_W, x1 - x0) };
      const topRow = geoms.filter(({ g }) => Math.abs(g.y - y0) < GRID).length;
      cols = Math.min(members.length, Math.max(1, topRow));
    }
    const allMoths = members.every((m) => isMothTarget(m.target));
    if (allMoths && cols === 1) cols = 0; // the automatic choice is one column
    const id = `group:${Date.now().toString(36)}`;
    const gone = new Set(picked.map((w) => w.id));
    const layout = Object.fromEntries(Object.entries(d.layout).filter(([k]) => !gone.has(k)));
    layout[id] = slot;
    // The group can come out taller than the cards it replaces: move the
    // cards it would cover down by the overlap, keeping their arrangement.
    const group = { members, cols };
    const bottom = slot.y + groupHeight(group, slot.width) + ARRANGE_GAP;
    const across = (g) => g.x < slot.x + slot.width && slot.x < g.x + (g.width || DEFAULT_TILE_W);
    const below = d.widgets.filter((w) => !gone.has(w.id))
      .map((w) => ({ w, g: geomOf(d, w.id) }))
      .filter(({ g }) => g.y >= slot.y && across(g));
    const top = below.length ? Math.min(...below.map(({ g }) => g.y)) : Infinity;
    if (top < bottom) {
      const shift = bottom - top;
      below.forEach(({ w, g }) => { layout[w.id] = { ...g, y: g.y + shift }; });
    }
    const at = d.widgets.findIndex((w) => gone.has(w.id));
    const widgets = d.widgets.filter((w) => !gone.has(w.id));
    widgets.splice(at < 0 ? widgets.length : Math.min(at, widgets.length), 0,
      { id, type: GROUP_TYPE, members, cols });
    return { ...d, widgets, layout };
  });
  const groupSelected = () => { groupCards([...selected]); setSelected(new Set()); };
  const updateGroup = (id, patch) => editView((d) => ({
    ...d,
    widgets: d.widgets.map((w) => {
      if (w.id !== id) return w;
      const next = { ...w, ...patch };
      if (!next.title) delete next.title;
      return next;
    }),
  }));
  // Ungroup: the members come back as their own cards, laid out on the
  // group's grid where the group was.
  const ungroup = (id) => editView((d) => {
    const g = d.widgets.find((w) => w.id === id);
    if (!g) return d;
    const box = geomOf(d, id);
    const cols = groupColumns(g);
    const cellW = Math.max(160, Math.floor((box.width - (cols - 1) * ARRANGE_GAP) / cols));
    const layout = { ...d.layout };
    delete layout[id];
    const present = presentIds(d.widgets.filter((w) => w.id !== id));
    const back = g.members.map((m) => ({ id: memberId(m), type: m.type, target: m.target }))
      .filter((w) => !present.has(w.id));
    back.forEach((w, i) => {
      const shape = isMothTarget(w.target) ? 4 : (ratios[w.id] || 16 / 9);
      const rowH = Math.round(cellW / shape) + ARRANGE_GAP;
      layout[w.id] = { x: box.x + (i % cols) * (cellW + ARRANGE_GAP), y: box.y + Math.floor(i / cols) * rowH, width: cellW };
    });
    const at = d.widgets.findIndex((w) => w.id === id);
    const widgets = [...d.widgets];
    widgets.splice(at, 1, ...back);
    return { ...d, widgets, layout };
  });

  const widgetFor = (key) => {
    if (key.startsWith("widget:")) return { id: key, type: key.slice("widget:".length) };
    if (key.startsWith("sound:")) return { id: key, type: "sound", target: key.slice("sound:".length) };
    return { id: key, type: "stream", target: key.slice("stream:".length) };
  };
  // Where a new card goes: the first free spot (scanning rows from the top
  // left, on the snap grid) where it overlaps no card on the canvas as
  // drawn; else under everything.
  const slotFor = (w) => {
    const isStream = w.type === "stream";
    const width = isStream ? DEFAULT_TILE_W : PANEL_COL_W;
    const estH = isStream ? Math.round(width / (String(w.target).includes(":") ? 4 : 16 / 9)) + 4
      : PANEL_H_ESTIMATE;
    const canvasW = canvasSize.width || 1200;
    const canvasH = canvasSize.height || 800;
    const rects = canvasNode
      ? [...canvasNode.querySelectorAll("[data-tile-id]")].map((el) => ({
        x: el.offsetLeft, y: el.offsetTop, w: el.offsetWidth, h: el.offsetHeight }))
      : [];
    const g = ARRANGE_GAP;
    const free = (x, y) => rects.every((r) => x + width + g <= r.x || r.x + r.w + g <= x
      || y + estH + g <= r.y || r.y + r.h + g <= y);
    let spot = null;
    for (let y = g; !spot && y + estH <= canvasH; y += GRID) {
      for (let x = g; x + width <= canvasW; x += GRID) {
        if (free(x, y)) { spot = { x, y }; break; }
      }
    }
    if (!spot) {
      const bottom = rects.reduce((m, r) => Math.max(m, r.y + r.h), 0);
      spot = { x: g, y: Math.ceil((bottom + g) / GRID) * GRID };
    }
    const slotY = spot.y;
    const roomBelow = canvasH - slotY - ARRANGE_GAP - TILE_GRIP_PX;
    return {
      x: spot.x,
      y: slotY,
      width: isStream ? DEFAULT_TILE_W : PANEL_COL_W, // panels stay content-sized
      ...(isStream ? {} : { maxHeight: Math.min(PANEL_MAX_H_CAP, Math.max(PANEL_MIN_H, roomBelow)) }),
    };
  };
  const addFromCatalog = (key) => {
    const w = widgetFor(key);
    setArranging(true);
    if (!draftRef.current.id) {
      // The Default layout follows the modules and can't hold extra cards:
      // adding one saves it as a named view first, with the card on it.
      const name = window.prompt("Adding a card saves this layout as a view. Name it:", "Overview");
      if (!name || !name.trim()) return;
      const { maxHeight: _mh, ...slot } = slotFor(w);
      pendingCreateRef.current = true;
      saveView(viewPayload({
        id: undefined, name: name.trim(),
        widgets: [...cleanWidgets(), w.target ? { id: w.id, type: w.type, target: w.target } : { id: w.id, type: w.type }],
        layout: { ...materialisedLayout(), [w.id]: slot },
      }));
      return;
    }
    setDraft((d) => {
      const slot = slotFor(w);
      return { ...d, widgets: [...d.widgets, w], layout: { ...d.layout, [w.id]: slot } };
    });
    // On a full view it goes under everything: bring it into sight.
    // (Once it has drawn at its full height.)
    setTimeout(() => {
      const el = canvasNode?.querySelector(`[data-tile-id="${CSS.escape(w.id)}"]`);
      if (!el) return;
      const c = canvasNode;
      const below = el.offsetTop + el.offsetHeight + ARRANGE_GAP - (c.scrollTop + c.clientHeight);
      const above = c.scrollTop - (el.offsetTop - TILE_GRIP_PX - ARRANGE_GAP);
      if (below > 0) c.scrollTo({ top: c.scrollTop + below, behavior: "smooth" });
      else if (above > 0) c.scrollTo({ top: c.scrollTop - above, behavior: "smooth" });
    }, 500);
  };
  // Auto arrange: the whole view laid out afresh for this screen (see
  // autoArrange.js), from each card's content height as drawn now. A card
  // that had to be shortened gets that height (it scrolls inside); the
  // rest stay content-sized. Undo puts the old layout back.
  // Two steps: lay the cards out from estimates with every stream at its
  // natural height, then measure how each stream and group actually drew
  // (its shape, and a group's fixed header) and lay them out again from
  // that, so nothing overlaps or leaves gaps from a wrong guess.
  const autoArrangeNow = (measured = null) => {
    const canvas = canvasNode;
    if (!canvas) return;
    const natural = {};
    for (const el of canvas.querySelectorAll("[data-tile-id]")) {
      const body = el.querySelector(".dash-tile__body");
      const inner = body?.firstElementChild;
      natural[el.dataset.tileId] = Math.max(inner?.scrollHeight ?? 0, inner?.offsetHeight ?? 0)
        || body?.scrollHeight || PANEL_H_ESTIMATE;
    }
    const list = widgetsRef.current;
    const mains = list.filter(isMainWidget);
    const panels = list.filter((w) => !isMainWidget(w));
    const out = autoArrange({
      mains: mains.map((w) => ({ id: w.id, ...(measured?.[w.id] ?? { shape: shapeOf(w) }),
        stretch: w.type === GROUP_TYPE ? groupStretches(w) : w.type === "stream" && isMothTarget(w.target) })),
      panels: panels.map((w) => ({ id: w.id, type: w.type, h: natural[w.id] ?? autoHeights[w.id] ?? PANEL_H_ESTIMATE })),
      box: { w: canvas.clientWidth, h: canvas.clientHeight }, gap: ARRANGE_GAP, grip: TILE_GRIP_PX,
      chrome: STREAM_TILE_CHROME, panelW: PANEL_COL_W, panelCapH: PANEL_MAX_H_CAP,
    });
    setDraft((d) => {
      const layout = {};
      for (const [id, t] of Object.entries(out)) {
        const next = { x: t.x, y: t.y, width: t.width };
        if (t.maxHeight != null) {
          next.maxHeight = t.maxHeight;
          // Shortened below its content: fixed at that height (saved).
          if (t.maxHeight + 2 < Math.min(natural[id] ?? Infinity, PANEL_MAX_H_CAP)) next.height = t.maxHeight;
        }
        if (t.height != null && measured) next.height = t.height; // a stretched stream or group
        layout[id] = next;
      }
      return { ...d, layout };
    });
    if (measured) return;
    // Measure the streams as drawn at their new widths, then lay out again.
    setTimeout(() => {
      const m = {};
      for (const w of mains) {
        const el = canvas.querySelector(`[data-tile-id="${CSS.escape(w.id)}"]`);
        if (!el || !el.offsetWidth || !el.offsetHeight) continue;
        const head = w.type === GROUP_TYPE ? (el.querySelector(".stream-group__head")?.offsetHeight ?? 0) : 0;
        const extra = head + STREAM_TILE_CHROME;
        const body = el.offsetHeight - extra;
        if (body > 4) m[w.id] = { shape: el.offsetWidth / body, extra };
      }
      autoArrangeNow(m);
    }, 300);
  };

  // ── view management (all admin-gated server-side) ────────────────────
  const newView = () => {
    const name = window.prompt("New view name", "Overview");
    if (name && name.trim()) {
      pendingCreateRef.current = true;
      saveView({ name: name.trim(), group: "", widgets: defaultWidgets(moduleList, audioLevels), layout: {} });
    }
  };
  const saveAsView = () => {
    const name = window.prompt("Name this view", draftRef.current.group
      || READY_VIEWS.find((v) => v.key === draftRef.current.ready)?.name || "Overview");
    if (name && name.trim()) {
      pendingCreateRef.current = true;
      saveView(viewPayload({ id: undefined, name: name.trim() }));
    }
  };
  const duplicateView = () => {
    const name = window.prompt("Name for the copy", `${draft.name} copy`);
    if (name && name.trim()) {
      pendingCreateRef.current = true;
      saveView(viewPayload({ id: undefined, name: name.trim() }));
    }
  };
  const renameView = () => {
    const name = window.prompt("Rename view", draft.name);
    if (name && name.trim()) setDraft((d) => ({ ...d, name: name.trim() }));
  };
  const removeView = () => {
    if (draft.id && window.confirm(`Delete the "${draft.name}" view?`)) {
      deleteView(draft.id);
    }
  };
  const pickView = (id) => {
    // Flush any edit still inside the auto-save debounce before leaving.
    if (loggedIn && draftLoadedRef.current && draftRef.current.id) {
      saveView(viewPayload());
    }
    setActiveViewId(id);
    writeLS(LS_VIEW, id);
  };

  // Widgets that could still be added to the current saved view.
  const catalog = useMemo(() => {
    const present = presentIds(widgets);
    const out = [];
    CARDS.forEach((c) => {
      const key = `widget:${c.type}`;
      if (!present.has(key) && (c.offer?.({ moduleList }) ?? true)) out.push({ key, label: c.label });
    });
    groupModules.filter(isStreamModule).forEach((m) => {
      const id = `stream:${m.id}`;
      if (!present.has(id) && m.type !== "microphone") out.push({ key: id, label: streamInfo(m).label });
      // A microphone module offers each AudioMoth as its own card (target
      // "<module>:<serial>"), never the module as a whole: the ones it
      // reports levels for, and the named ones.
      if (m.type === "microphone") {
        const names = m.config?.audiomoth_labels ?? {};
        const serials = new Set(Object.keys(names));
        Object.values(audioLevels).forEach((l) => { if (l.module_id === m.id) serials.add(l.serial); });
        [...serials].sort((a, b) => String(names[a] || a).localeCompare(String(names[b] || b), undefined, { numeric: true }))
          .forEach((sn) => {
            const mid = `stream:${m.id}:${sn}`;
            if (!present.has(mid)) {
              out.push({ key: mid, label: `${names[sn] || sn} · ${m.name || m.id} (AudioMoth)` });
            }
          });
      }
    });
    groupModules.filter(isSoundModule).forEach((m) => {
      const id = `sound:${m.id}`;
      if (!present.has(id)) out.push({ key: id, label: `Play sound: ${m.name || m.id}` });
    });
    return out;
  }, [widgets, groupModules, audioLevels, moduleList]);

  const canManage = loggedIn;
  const savingHint = !draft.id
    ? `${draft.ready || draft.group ? "Ready-made view" : "Default layout"} — Save as a view to keep changes`
    : !loggedIn
    ? "Log in to save changes"
    : pendingSave
    ? "Saving…"
    : "All changes saved";

  // "+ Add card": in the toolbar and beside its folded tab, so it's always
  // in sight. Disabled with the reason when there's nothing to add or no
  // admin is signed in (views are saved on the controller).
  const addCard = (
    <select
      className="dashboard-add-widget"
      value=""
      disabled={!canManage || catalog.length === 0}
      title={!canManage ? "Log in to add cards" : catalog.length === 0
        ? "Everything is already on this view" : "Add a card to this view"}
      onChange={(e) => { if (e.target.value) addFromCatalog(e.target.value); e.target.value = ""; }}
    >
      <option value="">+ Add card</option>
      {catalog.map((c) => (
        <option key={c.key} value={c.key}>{c.label}</option>
      ))}
    </select>
  );

  // Arrange / Done, and Undo · Redo while arranging. Saved views need an
  // admin; the unsaved Default layout can be arranged by anyone (nothing is
  // kept until it's saved as a view).
  const canArrange = canManage || !draft.id;
  // A link that opens this view on a wall monitor: no sidebar or toolbar,
  // scaled to fit the screen.
  const [copied, setCopied] = useState(false);
  const copyWallLink = () => {
    const u = new URL(window.location.href);
    u.search = "";
    u.hash = "";
    if (draft.id) u.searchParams.set("view", draft.id);
    else if (draft.group) u.searchParams.set("view", `group ${draft.group}`);
    else if (draft.ready) u.searchParams.set("view", draft.ready);
    u.searchParams.set("kiosk", "1");
    u.searchParams.set("fit", "1");
    const done = () => { setCopied(true); setTimeout(() => setCopied(false), 2000); };
    navigator.clipboard?.writeText(u.toString()).then(done, () => window.prompt("Wall display link:", u.toString()));
  };
  const exitKiosk = () => {
    const next = new URLSearchParams(params);
    ["kiosk", "cycle", "fit"].forEach((k) => next.delete(k));
    setParams(next);
  };

  // Fit to screen: scale the cards so the whole view fits the canvas (up to
  // 2x on a big wall screen). Off while arranging, so drags stay 1:1.
  const fitRef = useRef(null);
  const [fitScale, setFitScale] = useState(1);
  useEffect(() => {
    if (!fit || arranging || isCompact) { setFitScale(1); return undefined; }
    const measure = () => {
      const box = fitRef.current;
      const canvas = canvasNode;
      if (!box || !canvas) return;
      let right = 0;
      let bottom = 0;
      for (const el of box.querySelectorAll(":scope > .dash-tile")) {
        right = Math.max(right, el.offsetLeft + el.offsetWidth);
        bottom = Math.max(bottom, el.offsetTop + el.offsetHeight);
      }
      if (!right || !bottom) return;
      const sc = Math.min(2, (canvas.clientWidth - 8) / right, (canvas.clientHeight - 8) / bottom);
      setFitScale((cur) => (Math.abs(cur - sc) < 0.01 ? cur : Math.round(sc * 1000) / 1000));
    };
    measure();
    const t = setInterval(measure, 1000);
    return () => clearInterval(t);
  }, [fit, arranging, isCompact, canvasNode, effectiveLayout]);

  // A card whose module isn't connected; while arranging, "Point at…"
  // moves it (place and size kept) to another module of its kind.
  const missingCard = (w) => {
    const opts = arranging ? retargetOptions(w) : [];
    return (
      <div className="dashboard-widget-missing">
        <span>{w.target}</span>
        <span>not on the rig</span>
        {opts.length > 0 && (
          <select className="dashboard-retarget" value="" aria-label="Point this card at another module"
            onChange={(e) => { if (e.target.value) retarget(w, e.target.value); }}>
            <option value="">Point at…</option>
            {opts.map((o) => <option key={o.target} value={o.target}>{o.label}</option>)}
          </select>
        )}
      </div>
    );
  };

  // One card's content: a stream (camera, AudioMoth, TTL monitor), a sound
  // player or a registry card. `inGroup`: drawn inside a stream group, where
  // a missing module is only named (no "Point at…").
  const renderCard = (w, inGroup = false) => {
    const isStream = w.type === "stream";
    const isSound = w.type === "sound";
    const [targetId, mothSerial] = isStream || isSound ? String(w.target).split(":") : [];
    const mod = isStream || isSound ? moduleList.find((m) => m.id === targetId) : null;
    const info = isStream && mod ? streamInfo(mod) : null;
    const missing = (x) => (inGroup ? (
      <div className="dashboard-widget-missing"><span>{x.target}</span><span>not on the rig</span></div>
    ) : missingCard(x));
    if (isStream && mothSerial) {
      return mod ? <AudioMothStreamCard module={mod} serial={mothSerial} /> : missing(w);
    }
    if (isStream && isFitStream(mod) && info) {
      return <FitStreamCard module={mod} port={info.port} label={info.label} />;
    }
    if (isStream) {
      return mod && info ? (
        <MJPEGStreamCard
          ip={mod.ip}
          port={info.port}
          label={info.label}
          isRecording={mod.status === "RECORDING"}
          onAspectRatio={noteRatio(w.id)}
          syncStatus={mod.config_sync_status}
          settingsId={mod.id}
          module={mod}
        />
      ) : missing(w);
    }
    if (isSound) return mod ? <SoundPlayWidget module={mod} /> : missing(w);
    if (CARD_BY_TYPE[w.type]) {
      return React.createElement(CARD_BY_TYPE[w.type].Component, { moduleList, modules: groupModules });
    }
    return (
      <div className="dashboard-widget-missing">
        <span>{w.type}</span>
        <span>not a card in this build</span>
      </div>
    );
  };

  const currentViewValue = draft.id || (draft.ready ? READY_PREFIX + draft.ready
    : draft.group ? GROUP_PREFIX + draft.group : SYNTHETIC);
  // The view's name, for the folded tab and hints.
  const viewLabel = draft.id ? draft.name
    : draft.ready ? (READY_VIEWS.find((v) => v.key === draft.ready)?.name ?? "Default layout")
      : draft.group ? `Group ${draft.group}` : "Default layout";

  return (
    <div className={`dashboard${arranging ? " dashboard--arranging" : ""}${kiosk ? " dashboard--kiosk" : ""}`}>
      {kiosk && (
        <button type="button" className="dashboard-kiosk-exit" onClick={exitKiosk}
          title="Leave the wall display (sidebar and toolbar back)">Exit wall display</button>
      )}
      {/* At rest: two tabs hanging from the top edge, the view menu (switch
          view, fit to screen, wall display link) and Arrange. Arranging
          opens one bar with everything for editing the view. */}
      {!kiosk && !isCompact && !arranging && (
        <div className="dashboard-toolbar-tabs">
          <div className="dashboard-view-menu" ref={viewMenuRef}>
            <button type="button" className="dashboard-tab-btn dashboard-view-menu__btn"
              aria-haspopup="menu" aria-expanded={viewMenuOpen}
              onClick={() => setViewMenuOpen((o) => !o)} title="Switch view, fit to screen, wall display link">
              {viewLabel}<span aria-hidden="true"> ▾</span>
            </button>
            {viewMenuOpen && (
              <div className="dashboard-view-menu__list" role="menu">
                <div className="dashboard-view-menu__head">Ready-made</div>
                {[{ value: SYNTHETIC, label: "Default layout" },
                  ...READY_VIEWS.map((v) => ({ value: READY_PREFIX + v.key, label: v.name })),
                  ...groups.map((g) => ({ value: GROUP_PREFIX + g, label: `Group ${g}` }))].map((o) => (
                  <button key={o.value} type="button" role="menuitemradio" className="dashboard-view-menu__item"
                    aria-checked={currentViewValue === o.value}
                    onClick={() => { setViewMenuOpen(false); pickView(o.value); }}>{o.label}</button>
                ))}
                {views.length > 0 && <div className="dashboard-view-menu__head">Saved views</div>}
                {views.map((v) => (
                  <button key={v.id} type="button" role="menuitemradio" className="dashboard-view-menu__item"
                    aria-checked={currentViewValue === v.id}
                    onClick={() => { setViewMenuOpen(false); pickView(v.id); }}>
                    {v.name}{v.id === defaultId ? "  ★" : ""}
                  </button>
                ))}
                <div className="dashboard-view-menu__sep" />
                <button type="button" role="menuitemcheckbox" className="dashboard-view-menu__item"
                  aria-checked={fit}
                  onClick={() => { setFitPref(!fit); writeLS(LS_FIT, fit ? "" : "1"); }}
                  title="Scale the whole view to fit this screen (this browser)">Fit to screen</button>
                <button type="button" role="menuitem" className="dashboard-view-menu__item dashboard-view-menu__item--plain"
                  onClick={copyWallLink}
                  title="Copy a link that opens this view on a wall monitor: no sidebar or toolbar, scaled to fit">
                  {copied ? "Link copied" : "Copy wall display link"}
                </button>
              </div>
            )}
          </div>
          <button type="button" className="dashboard-tab-btn" onClick={() => setArranging(true)}
            disabled={!canArrange}
            title={canArrange ? "Move, resize, add, group and remove cards; save, rename or delete this view"
              : "Log in to arrange this view"}>
            Arrange
          </button>
        </div>
      )}
      {!kiosk && !isCompact && arranging && (
        <div className="dashboard-toolbar">
          <div className="dashboard-view-picker">
            <span className="dashboard-toolbar__title">Arranging <strong>{viewLabel}</strong></span>
            {!draft.id ? (
              <button type="button" className="dashboard-panel-toggle" onClick={saveAsView}
                disabled={!canManage}
                title={canManage ? "Save this layout as a named view" : "Log in to save views"}>
                Save as view…
              </button>
            ) : (
              <>
                <button type="button" className="dashboard-panel-toggle" onClick={renameView} disabled={!canManage}>Rename</button>
                <button type="button" className="dashboard-panel-toggle" onClick={duplicateView} disabled={!canManage}>Duplicate</button>
                <button type="button" className="dashboard-panel-toggle" onClick={() => setDefaultView(draft.id)}
                  disabled={!canManage || draft.id === defaultId} title="Show this view by default">
                  {draft.id === defaultId ? "Default ★" : "Set default"}
                </button>
                <button type="button" className="dashboard-panel-toggle" onClick={removeView} disabled={!canManage}>Delete</button>
              </>
            )}
            <button type="button" className="dashboard-panel-toggle" onClick={newView} disabled={!canManage}>New view</button>
          </div>
          <div className="dashboard-toolbar-right">
            <button type="button" className="dashboard-panel-toggle" onClick={() => stepHistory(true)}
              disabled={!canUndo} title="Undo (Ctrl+Z)" aria-label="Undo">↶</button>
            <button type="button" className="dashboard-panel-toggle" onClick={() => stepHistory(false)}
              disabled={!canRedo} title="Redo (Ctrl+Shift+Z)" aria-label="Redo">↷</button>
            {addCard}
            <button type="button" className="dashboard-panel-toggle" onClick={groupSelected}
              disabled={selected.size < 2}
              title={selected.size < 2 ? "Shift-click two or more stream cards, then group them into one card"
                : `Put the ${selected.size} selected cards in one card, moved together`}>
              {selected.size >= 2 ? `Group ${selected.size}` : "Group"}
            </button>
            <button type="button" className="dashboard-panel-toggle" onClick={() => autoArrangeNow()}
              title="Lay the whole view out afresh for this screen: streams as large as they go, the other cards in columns beside them (Undo puts it back)">
              Auto arrange
            </button>
            <span className="dashboard-saving-hint">{savingHint}</span>
            <button type="button" className="dashboard-panel-toggle dashboard-toolbar__done"
              onClick={() => { commitHistory(); setArranging(false); setGuides(null); }}
              title="Lock the cards in place">Done</button>
          </div>
        </div>
      )}
      {error && (
        <div className="dashboard-view-error" role="alert">
          {error}
          <button type="button" onClick={clearError} aria-label="Dismiss">✕</button>
        </div>
      )}

      {isCompact ? (
        /* ── Compact: stream grid + status below ── */
        <div className="dashboard-compact">
          {moduleList.filter(isStreamModule).length === 0 ? (
            <div className="dashboard-no-cameras">No streams connected</div>
          ) : (
            <div
              className="dashboard-compact-streams"
              style={{ gridTemplateColumns: `repeat(${Math.min(2, Math.max(1, moduleList.filter(isStreamModule).length))}, 1fr)` }}
            >
              {moduleList.filter(isStreamModule).flatMap((m) => {
                if (m.type === "microphone") {
                  return mothSerials(m, audioLevels).map((sn) => (
                    <AudioMothStreamCard key={`${m.id}:${sn}`} module={m} serial={sn} />
                  ));
                }
                const info = streamInfo(m);
                if (isFitStream(m)) {
                  return <FitStreamCard key={m.id} module={m} port={info.port} label={info.label} />;
                }
                return (
                  <MJPEGStreamCard
                    key={m.id}
                    ip={m.ip}
                    port={info.port}
                    label={info.label}
                    isRecording={m.status === "RECORDING"}
                    syncStatus={m.config_sync_status}
                    className={info.isCamera ? "" : "mjpeg-stream-card--fit"}
                    module={m}
                  />
                );
              })}
            </div>
          )}
          <div className="dashboard-compact-panel">
            {CARDS.filter((c) => c.inDefault?.({ moduleList })).map((c) =>
              React.createElement(c.Component, { key: c.type, moduleList, modules: moduleList }))}
            {moduleList.filter(isSoundModule).map((m) => <SoundPlayWidget key={m.id} module={m} />)}
          </div>
        </div>
      ) : (
        /* ── Wide: every widget is a free-positioned tile on one canvas ── */
        <div className="dashboard-main">
          {missingWidgets.length > 0 && canManage && !kiosk && (
            <div className="dashboard-stale-banner" role="status">
              {missingWidgets.length === 1 ? "1 card shows a module" : `${missingWidgets.length} cards show modules`}
              {" "}that {missingWidgets.length === 1 ? "isn't" : "aren't"} on the rig
              <span className="dashboard-stale-ids">({missingWidgets.map(moduleIdOf).filter((x, i, a) => a.indexOf(x) === i).join(", ")})</span>
              <button type="button" onClick={removeMissing}>Remove {missingWidgets.length === 1 ? "it" : "them"}</button>
              {!arranging && (
                <button type="button" onClick={() => setArranging(true)}
                  title="Each card then offers Point at… another module">Point at another module…</button>
              )}
            </div>
          )}
          <div className={`dashboard-arrange-canvas${guides ? " dashboard-arrange-canvas--snapping" : ""}${arranging ? " dashboard-arrange-canvas--arranging" : ""}`} ref={canvasRef}>
            {guides?.v.map((gx) => <div key={`v${gx}`} className="dashboard-snap-guide dashboard-snap-guide--v" style={{ left: gx }} />)}
            {guides?.h.map((gy) => <div key={`h${gy}`} className="dashboard-snap-guide dashboard-snap-guide--h" style={{ top: gy }} />)}
            <div className="dashboard-fit" ref={fitRef}
              style={fitScale !== 1 ? { transform: `scale(${fitScale})` } : undefined}>
            {widgets.map((w) => {
              const t = effectiveLayout[w.id] || { x: 0, y: 0, width: DEFAULT_TILE_W };
              const isGroup = w.type === GROUP_TYPE;
              const isStream = w.type === "stream";
              // An AudioMoth card's target is "<module>:<serial>".
              const [targetId, mothSerial] = isStream ? String(w.target).split(":") : [];
              const mod = isStream ? moduleList.find((m) => m.id === targetId) : null;
              // A main card (e.g. the habitat map) sizes its content to the
              // card, so it has no height of its own: from its shape until
              // resized, or it collapses to its title bar.
              const card = CARD_BY_TYPE[w.type];
              const cardH = t.height ?? (card?.place === "main"
                ? Math.round(t.width / (card.shape || 1)) : undefined);
              return (
                <DraggableTile
                  key={w.id}
                  tileId={w.id}
                  x={t.x}
                  y={t.y}
                  width={t.width}
                  height={isGroup && !groupStretches(w) ? undefined : cardH}
                  maxHeight={t.maxHeight}
                  zIndex={zOrder.indexOf(w.id) + 1 || undefined}
                  ratio={isStream ? (ratios[w.id] || 16 / 9) : undefined}
                  resize={isStream && !mothSerial && !isFitStream(mod) ? "aspect" : "both"}
                  selected={selected.has(w.id)}
                  onSelectToggle={arranging && isGroupable(w) ? () => toggleSelected(w.id) : undefined}
                  gap={ARRANGE_GAP}
                  onGuides={setGuides}
                  bounds={canvasSize}
                  onChange={(patch) => updateTile(w.id, isGroup && !groupStretches(w) ? widthOnly(patch) : patch)}
                  onRemove={draft.id ? () => removeWidget(w.id) : undefined}
                  locked={!arranging}
                  onAutoHeight={isStream && !mothSerial && !isFitStream(mod) ? undefined : noteAutoHeight(w.id)}
                  onActivate={() => bringToFront(w.id)}
                >
                  {isGroup ? (
                    <StreamGroupCard widget={w} arranging={arranging}
                      renderMember={(m) => renderCard({ id: memberId(m), type: m.type, target: m.target }, true)}
                      onChange={(patch) => updateGroup(w.id, patch)}
                      onUngroup={() => ungroup(w.id)} />
                  ) : renderCard(w)}
                </DraggableTile>
              );
            })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default Dashboard;
