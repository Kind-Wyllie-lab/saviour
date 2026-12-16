import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import StreamImage from "/src/basic/components/StreamImage/StreamImage";
import useAudioLevels, { isStale } from "/src/hooks/useAudioLevels";
import { audiomothStackUrl, videoFeedUrl } from "/src/basic/utils/streamUrls";
import "./AudioMothTiles.css";

// A microphone module's live monitor as one tile per AudioMoth. The module
// sends every tile in one stream (/video_feed/_stack: the plots stacked top
// to bottom, plot only), held by one hidden <img>, and each tile's <canvas>
// draws its slice: one connection per module however many tiles (browsers
// allow 6 per host), and the page lays tiles out. Label, level meter and
// CLIP flag come from the module's audio_levels status, which also says
// which AudioMoths there are; units in monitoring.off are left out. Older
// modules (no levels within FALLBACK_AFTER_MS) get the combined /video_feed
// picture instead.
//
// Canvases, not <img>s, for the same reason as StreamImage: browser image
// tools attach to <img> and upload the picture.

const DB_MIN = -80;
const FALLBACK_AFTER_MS = 6000;
const RECONNECT_MS = 2500;

const levelPct = (db) =>
  Math.max(0, Math.min(100, ((Number(db) - DB_MIN) / -DB_MIN) * 100));

const meterClass = (db) => (db > -12 ? "hot" : db > -28 ? "warm" : "ok");

function Meter({ level, stale }) {
  const fill = stale ? 0 : levelPct(level.level_db);
  const hold = stale ? 0 : levelPct(level.hold_db ?? level.peak_db);
  return (
    <div className="am-meter" title={stale ? "No level data" : `Level ${level.level_db} dBFS, peak ${level.peak_db} dBFS`}>
      <div className={`am-meter__fill am-meter__fill--${meterClass(level.level_db)}`} style={{ width: `${fill}%` }} />
      {hold > 0 && <div className="am-meter__hold" style={{ left: `${hold}%` }} />}
    </div>
  );
}

function Tile({ level, canvasRef }) {
  const stale = isStale(level);
  return (
    <div className={`am-tile${stale ? " am-tile--stale" : ""}`}>
      <div className="am-tile__head">
        <span className="am-tile__label" title={level.serial}>{level.label || level.serial}</span>
        {level.clipping && !stale && (
          <span className="am-tile__clip">CLIP {Number(level.clip_pct ?? 0).toFixed(1)}%</span>
        )}
        <span className="am-tile__db">{stale ? "no signal" : `${Number(level.level_db).toFixed(0)} dBFS`}</span>
      </div>
      <Meter level={level} stale={stale} />
      <canvas ref={canvasRef} width={16} height={4} role="img"
        aria-label={`${level.label || level.serial} live plot`}
        className="am-tile__plot" onContextMenu={(e) => e.preventDefault()} />
    </div>
  );
}

// One hidden stream, sliced into `count` canvases every animation frame.
function useStackedStream(count) {
  const imgRef = useRef(null);
  const canvases = useRef([]);
  useEffect(() => {
    let raf = 0;
    let last = 0;
    const tick = (t) => {
      raf = requestAnimationFrame(tick);
      if (t - last < 33) return;
      last = t;
      const img = imgRef.current;
      if (!img || !img.complete || !img.naturalWidth || !count) return;
      const w = img.naturalWidth;
      const h = Math.floor(img.naturalHeight / count);
      canvases.current.slice(0, count).forEach((c, i) => {
        if (!c || !h) return;
        if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
        try { c.getContext("2d").drawImage(img, 0, i * h, w, h, 0, 0, w, h); } catch { /* next frame */ }
      });
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [count]);
  const setCanvas = useCallback((i) => (el) => { canvases.current[i] = el; }, []);
  return { imgRef, setCanvas };
}

function readLayout(layoutKey) {
  try { return localStorage.getItem(`saviour.micLayout.${layoutKey}`) || "stacked"; } catch { return "stacked"; }
}

// fixedLayout ("stacked" | "grid") drops the layout toggle (narrow strips);
// tileWidth overrides the px width asked of the module.
export default function AudioMothTiles({ module, port = 8081, layoutKey = "default", height = 150, mode, onLoad, fixedLayout, tileWidth }) {
  const levels = useAudioLevels();
  const [layout, setLayoutState] = useState(() => readLayout(layoutKey));
  const [waited, setWaited] = useState(false);
  const setLayout = (v) => {
    setLayoutState(v);
    try { localStorage.setItem(`saviour.micLayout.${layoutKey}`, v); } catch { /* nice-to-have */ }
  };

  useEffect(() => {
    setWaited(false);
    const t = setTimeout(() => setWaited(true), FALLBACK_AFTER_MS);
    return () => clearTimeout(t);
  }, [module.id]);

  const [streamKey, setStreamKey] = useState(() => Date.now());
  const retry = useRef(null);
  useEffect(() => () => clearTimeout(retry.current), []);
  const off = module.config?.monitoring?.off;
  const tiles = useMemo(() => {
    const hidden = new Set(Array.isArray(off) ? off.map(String) : []);
    return Object.values(levels)
      .filter((l) => l.module_id === module.id && !hidden.has(String(l.serial)))
      .sort((a, b) => String(a.label || a.serial).localeCompare(String(b.label || b.serial), undefined, { numeric: true }));
  }, [levels, module.id, off]);

  const serials = tiles.map((l) => l.serial);
  const { imgRef, setCanvas } = useStackedStream(serials.length);

  if (!tiles.length) {
    if (!waited) return <div className="am-tiles__waiting">Waiting for AudioMoth levels…</div>;
    return (
      <StreamImage
        className="am-tiles__combined"
        src={videoFeedUrl(module, { port, key: module.id })}
        alt={`${module.name || module.id} live monitor`}
        onLoad={onLoad}
      />
    );
  }

  const grid = (fixedLayout ?? layout) === "grid" && tiles.length > 1;
  const src = audiomothStackUrl(module, serials, {
    port, w: tileWidth ?? (grid ? 400 : 800), h: height, mode, key: streamKey,
    labels: tiles.map((l) => l.label || l.serial),
  });
  const onError = () => {
    clearTimeout(retry.current);
    retry.current = setTimeout(() => setStreamKey(Date.now()), RECONNECT_MS);
  };
  return (
    <div className="am-tiles" style={{ position: "relative" }}>
      {tiles.length > 1 && !fixedLayout && (
        <div className="am-tiles__layout" role="radiogroup" aria-label="Layout">
          {[["stacked", "☰", "Stacked"], ["grid", "▦", "Grid"]].map(([v, icon, title]) => (
            <button type="button" key={v} role="radio" aria-checked={layout === v} title={title}
              className={`am-tiles__layout-btn${layout === v ? " am-tiles__layout-btn--on" : ""}`}
              onClick={() => setLayout(v)}>{icon}</button>
          ))}
        </div>
      )}
      <div className={`am-tiles__list${grid ? " am-tiles__list--grid" : ""}`}>
        {tiles.map((l, i) => <Tile key={l.serial} level={l} canvasRef={setCanvas(i)} />)}
      </div>
      <img ref={imgRef} key={src} src={src} alt="" aria-hidden="true" draggable={false}
        className="stream-image__source" onLoad={onLoad} onError={onError} />
    </div>
  );
}
