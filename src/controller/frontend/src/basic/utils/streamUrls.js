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

const MOCK = import.meta.env.VITE_MOCK === "1";

const host = (m) => (typeof m === "string" ? m : m?.ip);

// A dual_camera Pi runs one module per camera ("dual_camera_<mac4>c<N>"),
// camera N serving its preview on 8080 + N (camera_base.stream_port); every
// other camera serves on 8080. Takes a module object, or an id string.
const DUAL_CAMERA_ID = /^dual_camera_[0-9a-f]{4}c(\d)$/i;
export function cameraPort(moduleOrId) {
  const id = typeof moduleOrId === "string" ? moduleOrId : moduleOrId?.id;
  const m = id ? DUAL_CAMERA_ID.exec(id) : null;
  return 8080 + (m ? Number(m[1]) : 0);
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
