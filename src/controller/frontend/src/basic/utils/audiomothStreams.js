// One connection per microphone module, shared by every AudioMoth card on
// the page. Each card subscribes (module, serial, canvas); the registry
// keeps a hidden <img> per module on /video_feed/_stack with the subscribed
// serials (sorted, so every card agrees on the order) and, every animation
// frame, draws each card's slice onto its canvas. Browsers open at most 6
// connections per host, so one stream per AudioMoth card would starve with
// two tabs on a 4-unit module.
import { audiomothStackUrl } from "./streamUrls";

const TILE_W = 640;
const TILE_H = 160;
const RETRY_MS = 2500;
const streams = new Map(); // moduleId -> {module, port, img, subs, serials, retry}
let raf = 0;
let nextId = 1;

function draw() {
  raf = streams.size ? requestAnimationFrame(draw) : 0;
  for (const s of streams.values()) {
    const img = s.img;
    if (!img.complete || !img.naturalWidth || !s.serials.length) continue;
    const w = img.naturalWidth;
    const h = Math.floor(img.naturalHeight / s.serials.length);
    for (const sub of s.subs.values()) {
      const i = s.serials.indexOf(sub.serial);
      const c = sub.canvas;
      if (i < 0 || !c || !h) continue;
      if (c.width !== w || c.height !== h) { c.width = w; c.height = h; sub.onSize?.(w, h); }
      try { c.getContext("2d").drawImage(img, 0, i * h, w, h, 0, 0, w, h); } catch { /* next frame */ }
    }
  }
}

function connect(s) {
  clearTimeout(s.retry);
  const serials = [...new Set([...s.subs.values()].map((x) => x.serial))].sort();
  const labels = serials.map((sn) => [...s.subs.values()].find((x) => x.serial === sn)?.label || sn);
  s.serials = serials;
  s.img.src = serials.length
    ? audiomothStackUrl(s.module, serials, { port: s.port, w: TILE_W, h: TILE_H, key: Date.now(), labels })
    : "";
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
  s = { module, port, img, subs: new Map(), serials: [], retry: 0 };
  img.onerror = () => {
    clearTimeout(s.retry);
    s.retry = setTimeout(() => s.subs.size && connect(s), RETRY_MS);
  };
  streams.set(module.id, s);
  if (!raf) raf = requestAnimationFrame(draw);
  return s;
}

/** Start drawing `serial`'s tile from `module` onto `canvas`; returns the
 *  unsubscribe function. `onSize(w, h)` fires when the tile size is known. */
export function subscribeAudioMoth(module, serial, canvas, { port = 8081, label, onSize } = {}) {
  const s = streamFor(module, port);
  const id = nextId++;
  const had = s.subs.size && [...s.subs.values()].some((x) => x.serial === serial);
  s.subs.set(id, { serial, canvas, label, onSize });
  if (!had) connect(s);
  return () => {
    s.subs.delete(id);
    if (!s.subs.size) {
      clearTimeout(s.retry);
      s.img.src = "";
      s.img.remove();
      streams.delete(module.id);
    } else if (![...s.subs.values()].some((x) => x.serial === serial)) {
      connect(s);
    }
  };
}

/** Reopen a module's shared stream (card ⟳ button). */
export function reconnectAudioMoths(moduleId) {
  const s = streams.get(moduleId);
  if (s) connect(s);
}
