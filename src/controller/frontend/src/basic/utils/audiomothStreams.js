// One connection per microphone module, shared by every AudioMoth card on
// the page. Each card subscribes (module, serial, canvas) and reports its
// plot's size; the registry keeps a hidden <img> per module on
// /video_feed/_stack with the subscribed serials (sorted, so every card
// agrees on the order), each rendered at its card's shape (`hs`), and every
// animation frame draws each card's slice onto its canvas. Browsers open at
// most 6 connections per host, so one stream per AudioMoth card would
// starve with two tabs on a 4-unit module.
import { audiomothStackUrl } from "./streamUrls";

const DEFAULT_W = 640;
const DEFAULT_H = 160;
const RETRY_MS = 2500;
const RESIZE_DEBOUNCE_MS = 400;
const streams = new Map(); // moduleId -> stream state (see streamFor)
let raf = 0;
let nextId = 1;

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

// Request size: one width for the stack (the widest card, in device px,
// rounded to 40 so small drags don't reconnect), a height per serial from
// its card's shape.
function plan(s) {
  const serials = [...new Set([...s.subs.values()].map((x) => x.serial))].sort();
  const subOf = (sn) => [...s.subs.values()].find((x) => x.serial === sn);
  const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
  const widest = Math.max(0, ...[...s.subs.values()].map((x) => x.size?.w || 0));
  const w = widest ? clamp(Math.round((widest * dpr) / 40) * 40, 320, 1280) : DEFAULT_W;
  const hs = serials.map((sn) => {
    const sz = subOf(sn)?.size;
    return sz?.w && sz?.h ? clamp(Math.round((w * sz.h) / sz.w), 60, 900) : DEFAULT_H;
  });
  return { serials, w, hs, labels: serials.map((sn) => subOf(sn)?.label || sn) };
}

// Slices of the current frame: the layout whose heights add up to the
// picture (the one just requested or the one before it, while the new
// stream starts), else equal bands.
function slices(s, img) {
  const H = img.naturalHeight;
  for (const L of [s.pending, s.active]) {
    if (!L) continue;
    const sum = L.hs.reduce((a, b) => a + b, 0);
    if (sum === H && img.naturalWidth === L.w) {
      if (L === s.pending) { s.active = L; s.pending = null; }
      let y = 0;
      return Object.fromEntries(L.serials.map((sn, i) => { const r = [sn, [y, L.hs[i]]]; y += L.hs[i]; return r; }));
    }
  }
  const L = s.pending || s.active;
  if (!L?.serials.length) return {};
  const h = Math.floor(H / L.serials.length);
  return Object.fromEntries(L.serials.map((sn, i) => [sn, [i * h, h]]));
}

function draw() {
  raf = streams.size ? requestAnimationFrame(draw) : 0;
  for (const s of streams.values()) {
    const img = s.img;
    if (!img.complete || !img.naturalWidth) continue;
    const at = slices(s, img);
    const w = img.naturalWidth;
    for (const sub of s.subs.values()) {
      const c = sub.canvas;
      const slot = at[sub.serial];
      if (!c || !slot || !slot[1]) continue;
      const [y, h] = slot;
      if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
      try { c.getContext("2d").drawImage(img, 0, y, w, h, 0, 0, w, h); } catch { /* next frame */ }
    }
  }
}

function connect(s) {
  clearTimeout(s.retry);
  clearTimeout(s.resizeTimer);
  const p = plan(s);
  s.pending = p;
  s.img.src = p.serials.length
    ? audiomothStackUrl(s.module, p.serials, { port: s.port, w: p.w, hs: p.hs, key: Date.now(), labels: p.labels })
    : "";
}

// Reconnect only when the plan moved enough to matter (>8 % in a height or
// a different width), debounced while a card is being resized.
function maybeReplan(s) {
  clearTimeout(s.resizeTimer);
  s.resizeTimer = setTimeout(() => {
    const cur = s.pending || s.active;
    const p = plan(s);
    const same = cur && cur.w === p.w && cur.serials.join() === p.serials.join()
      && cur.hs.every((h, i) => Math.abs(h - p.hs[i]) <= h * 0.08);
    if (!same) connect(s);
  }, RESIZE_DEBOUNCE_MS);
}

function streamFor(module, port) {
  let s = streams.get(module.id);
  if (s) { s.module = module; return s; }
  const img = document.createElement("img");
  img.alt = "";
  img.setAttribute("aria-hidden", "true");
  img.className = "stream-image__source";
  img.draggable = false;
  document.body.appendChild(img);
  s = { module, port, img, subs: new Map(), pending: null, active: null, retry: 0, resizeTimer: 0 };
  img.onerror = () => {
    clearTimeout(s.retry);
    s.retry = setTimeout(() => s.subs.size && connect(s), RETRY_MS);
  };
  streams.set(module.id, s);
  if (!raf) raf = requestAnimationFrame(draw);
  return s;
}

/** Start drawing `serial`'s tile from `module` onto `canvas`. Returns
 *  {unsubscribe, resize(w, h)}: call resize with the plot's CSS size so the
 *  module renders the tile at that shape. */
export function subscribeAudioMoth(module, serial, canvas, { port = 8081, label } = {}) {
  const s = streamFor(module, port);
  const id = nextId++;
  s.subs.set(id, { serial, canvas, label, size: null });
  maybeReplan(s);
  return {
    resize(w, h) {
      const sub = s.subs.get(id);
      if (!sub || !w || !h) return;
      sub.size = { w, h };
      maybeReplan(s);
    },
    unsubscribe() {
      s.subs.delete(id);
      if (!s.subs.size) {
        clearTimeout(s.retry);
        clearTimeout(s.resizeTimer);
        s.img.src = "";
        s.img.remove();
        streams.delete(module.id);
      } else {
        maybeReplan(s);
      }
    },
  };
}

/** Reopen a module's shared stream (card ⟳ button). */
export function reconnectAudioMoths(moduleId) {
  const s = streams.get(moduleId);
  if (s) connect(s);
}
