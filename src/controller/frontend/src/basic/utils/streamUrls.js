// Central place the frontend builds camera-module preview URLs.
//
// Normally these point straight at the module's own tiny Flask server
// (http://<module.ip>:8080/...), which the browser hits directly -- no
// controller proxy. In mock mode (npm run dev:mock) there are no modules, so
// we point at the dev server's /mock-media placeholder (see vite.config.js's
// mockMediaPlugin) instead of leaving broken <img>s everywhere.
//
// Accepts either a module object ({ ip, name, id }) or a bare ip string.
// `key` (a reconnect nonce) is appended as ?t= only when given, so callers
// that want a stable URL across re-renders keep one.

import { piInstance } from "./piInstances";

const MOCK = import.meta.env.VITE_MOCK === "1";

const host = (m) => (typeof m === "string" ? m : m?.ip);

// A dual_camera Pi runs one module per camera ("dual_camera_<mac4>c<N>"),
// camera N serving its preview on 8080 + N (camera_base.stream_port); every
// other camera serves on 8080. Takes a module object, or an id string.
export function cameraPort(moduleOrId) {
  const id = typeof moduleOrId === "string" ? moduleOrId : moduleOrId?.id;
  return 8080 + (piInstance(id)?.index ?? 0);
}
const label = (m) =>
  typeof m === "string" ? m : (m?.name || m?.id || "camera");

// A stream holds its connection open, and the browser allows only 6 per
// host, so in mock mode each stream comes from its own <label>.localhost
// (resolved to loopback by the browser), as real modules each have an IP.
function mockOrigin(moduleOrIp) {
  if (typeof window === "undefined" || window.location.hostname !== "localhost") return "";
  const slug = label(moduleOrIp).toLowerCase().replace(/[^a-z0-9-]/g, "-").replace(/^-+|-+$/g, "") || "camera";
  return `${window.location.protocol}//${slug}.localhost:${window.location.port}`;
}

/** Live MJPEG stream URL. */
export function videoFeedUrl(moduleOrIp, { port = cameraPort(moduleOrIp), key } = {}) {
  const nonce = key != null ? `t=${key}` : "";
  if (MOCK) {
    const q = `label=${encodeURIComponent(label(moduleOrIp))}${nonce ? `&${nonce}` : ""}`;
    return `${mockOrigin(moduleOrIp)}/mock-media/stream.svg?${q}`;
  }
  return `http://${host(moduleOrIp)}:${port}/video_feed${nonce ? `?${nonce}` : ""}`;
}

/** A module's monitor drawn at w x h px (/video_feed/fit; the TTL module),
 *  so a dashboard card's picture keeps readable text at any size. */
export function fitFeedUrl(module, { port, w, h, key } = {}) {
  const q = new URLSearchParams();
  if (w) q.set("w", Math.round(w));
  if (h) q.set("h", Math.round(h));
  if (key != null) q.set("t", key);
  if (MOCK) {
    q.set("label", label(module));
    return `${mockOrigin(module)}/mock-media/stream.svg?${q}`;
  }
  return `http://${host(module)}:${port}/video_feed/fit?${q}`;
}

/** One AudioMoth's live plot from a microphone module (port 8081,
 *  /video_feed/<serial>): the plot alone, sized w x h px; the page draws
 *  the label and meter. In mock mode, the mock media server's spectrogram
 *  for `label` (a habitat box), else a placeholder. */
export function audiomothTileUrl(module, serial, { port = 8081, w, h, mode, key, label: tileLabel } = {}) {
  const q = new URLSearchParams();
  if (w) q.set("w", Math.round(w));
  if (h) q.set("h", Math.round(h));
  if (mode) q.set("mode", mode);
  if (key != null) q.set("t", key);
  if (MOCK) {
    q.set("label", tileLabel || serial);
    q.set("mic", "1");
    const origin = mockOrigin(`${label(module)}-${tileLabel || serial}`);
    return `${origin}/mock-media/stream.svg?${q}`;
  }
  return `http://${host(module)}:${port}/video_feed/${encodeURIComponent(serial)}?${q}`;
}

/** All of a microphone module's tiles in one stream (/video_feed/_stack):
 *  the named AudioMoths' plots stacked top to bottom, each h px tall, for
 *  the page to cut into tiles. One connection per module (browsers allow 6
 *  per host). Mock: the simulator's spectrograms for `labels` (habitat
 *  boxes), stacked the same way. */
export function audiomothStackUrl(module, serials, { port = 8081, w, h, hs, ws, mode, key, labels } = {}) {
  const q = new URLSearchParams();
  if (w) q.set("w", Math.round(w));
  if (h) q.set("h", Math.round(h));
  if (hs?.length) q.set("hs", hs.map((x) => Math.round(x)).join(","));
  if (ws?.length) q.set("ws", ws.map((x) => Math.round(x)).join(","));
  if (mode) q.set("mode", mode);
  if (key != null) q.set("t", key);
  if (MOCK) {
    q.set("labels", (labels ?? serials).join(","));
    q.set("label", (labels ?? serials).join(","));
    q.set("mic", "1");
    return `${mockOrigin(`${label(module)}-mics`)}/mock-media/stream.svg?${q}`;
  }
  q.set("serials", serials.join(","));
  return `http://${host(module)}:${port}/video_feed/_stack?${q}`;
}

/** Single-frame JPEG snapshot URL. Served by MJPEGStreamServer on every
 *  module type that exposes a monitoring stream, at the same port as
 *  /video_feed (cameras 8080, microphone 8081, ttl 8082, rfid 8083). */
export function snapshotUrl(moduleOrIp, { port = cameraPort(moduleOrIp) } = {}) {
  const t = Date.now();
  if (MOCK) {
    return `/mock-media/frame.svg?t=${t}&label=${encodeURIComponent(label(moduleOrIp))}`;
  }
  return `http://${host(moduleOrIp)}:${port}/snapshot.jpg?t=${t}`;
}

/** The camera's latest exposure sample (histogram, clipping, verdict):
 *  camera_base's /exposure.json. null in mock mode (no module to ask). */
export function exposureUrl(moduleOrIp, { port = cameraPort(moduleOrIp) } = {}) {
  if (MOCK) return null;
  return `http://${host(moduleOrIp)}:${port}/exposure.json?t=${Date.now()}`;
}

// Drawn streams (AudioMoth spectrograms, TTL monitors) are rendered by the
// module at the size asked for, with text at a fixed pixel size. Past about
// 1280 x 800 ask for that (same shape) and let the browser scale it up, so
// on a fullscreen or very large card the text grows with the picture
// instead of shrinking relative to it.
export const DRAWN_MAX_W = 1280;
export const DRAWN_MAX_H = 800;
export function drawnSize(w, h) {
  const k = Math.max(1, w / DRAWN_MAX_W, h / DRAWN_MAX_H);
  return { w: w / k, h: h / k };
}
