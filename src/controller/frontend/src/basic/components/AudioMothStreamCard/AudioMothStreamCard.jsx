import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import "/src/basic/components/FullscreenVideo/FullscreenVideo.css";
import { Link } from "react-router";
import useAudioLevels, { isStale } from "/src/hooks/useAudioLevels";
import { subscribeAudioMoth, reconnectAudioMoths } from "/src/basic/utils/audiomothStreams";
import "/src/basic/components/MJPEGStreamCard/MJPEGStreamCard.css";
import "/src/basic/components/AudioMothTiles/AudioMothTiles.css";
import "./AudioMothStreamCard.css";

// One AudioMoth as a dashboard card (stream widget target "<module>:<serial>"),
// placed and sized like a camera card. Every card of the same module shares
// one connection (basic/utils/audiomothStreams.js); label, meter and CLIP come
// from the module's audio_levels status.

const DB_MIN = -80;

// A canvas fed with `serial`'s plot, sized to its box: used by the card and
// by its fullscreen view (both on the module's one shared connection).
function MothPlot({ module, serial, port, label, className, onClick, children }) {
  const canvasRef = useRef(null);
  const plotRef = useRef(null);
  // The plot is rendered at this box's shape: report its size as it changes.
  useEffect(() => {
    if (!canvasRef.current) return undefined;
    const sub = subscribeAudioMoth(module, serial, canvasRef.current, { port, label });
    const el = plotRef.current;
    const ro = el ? new ResizeObserver(() => sub.resize(el.clientWidth, el.clientHeight)) : null;
    if (el) { ro.observe(el); sub.resize(el.clientWidth, el.clientHeight); }
    return () => { ro?.disconnect(); sub.unsubscribe(); };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [module.id, module.ip, serial, port]);
  return (
    <div className={className} ref={plotRef} onClick={onClick}>
      <canvas ref={canvasRef} width={16} height={4} role="img"
        aria-label={`${label} live plot`} onContextMenu={(e) => e.preventDefault()} />
      {children}
    </div>
  );
}

function MothFullscreen({ module, serial, port, label, level, onClose }) {
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape") onClose(); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  // On <body>, so no dashboard tile's stacking order can cover it.
  return createPortal(
    <div className="fullscreen-overlay am-full">
      <div className="am-full__bar">
        <span className="am-card__label">{label} <span className="am-card__module">· {module.name || module.id}</span></span>
        <span className="am-card__db">
          {level?.clipping && !isStale(level) && <span className="am-tile__clip">CLIP</span>}
          {isStale(level) ? "" : `${Number(level.level_db).toFixed(0)} dBFS`}
        </span>
      </div>
      <MothPlot module={module} serial={serial} port={port} label={label} className="am-full__plot" />
      <button type="button" className="fullscreen-close-btn" onClick={onClose} aria-label="Close">✕</button>
    </div>,
    document.body,
  );
}
const pct = (db) => Math.max(0, Math.min(100, ((Number(db) - DB_MIN) / -DB_MIN) * 100));
const meterClass = (db) => (db > -12 ? "hot" : db > -28 ? "warm" : "ok");

function AudioMothStreamCard({ module, serial, port = 8081 }) {
  const levels = useAudioLevels();
  const level = levels[`${module.id}:${serial}`];
  const label = module.config?.audiomoth_labels?.[serial] || level?.label || serial;
  const stale = isStale(level);
  const [full, setFull] = useState(false);

  const off = (module.config?.monitoring?.off ?? []).map(String).includes(String(serial));
  const fill = stale ? 0 : pct(level.level_db);
  const hold = stale ? 0 : pct(level.hold_db ?? level.peak_db);

  return (
    <div className="mjpeg-stream-card card am-card">
      <MothPlot module={module} serial={serial} port={port} label={label}
        className="am-card__plot" onClick={() => setFull(true)}>
        {/* A chip over the plot's top-right corner (high frequencies, usually
              empty; band labels sit top-left): label, meter, dB always; the
              buttons on hover. The plot gets the whole card. */}
        <div className="am-card__bar" onClick={(e) => e.stopPropagation()}>
          <span className="am-card__label" title={`${module.name || module.id} · ${serial}`}>
            {label} <span className="am-card__module">· {module.name || module.id}</span>
          </span>
          <div className="am-meter am-card__meter">
            <div className={`am-meter__fill am-meter__fill--${meterClass(level?.level_db)}`} style={{ width: `${fill}%` }} />
            {hold > 0 && <div className="am-meter__hold" style={{ left: `${hold}%` }} />}
          </div>
          <span className="am-card__db">
            {level?.clipping && !stale && <span className="am-tile__clip">CLIP</span>}
            {stale ? "" : `${Number(level.level_db).toFixed(0)} dB`}
          </span>
          <button type="button" className="am-card__btn"
            onClick={(e) => { e.stopPropagation(); reconnectAudioMoths(module.id); }}
            title="Restart stream" aria-label="Restart stream">⟳</button>
          <Link to={`/settings#${module.id}`} className="am-card__btn"
            title="Module settings" aria-label="Module settings"
            onClick={(e) => e.stopPropagation()}>⚙</Link>
        </div>
        {module.status === "RECORDING" && <span className="mjpeg-rec-dot" title="Recording" />}
        {(off || stale) && (
          <div className="mjpeg-stream-restarting-overlay">
            <span>{off ? "Not monitored (Monitor tab)" : module.online === false ? "Module offline" : "No signal"}</span>
          </div>
        )}
      </MothPlot>
      {full && (
        <MothFullscreen module={module} serial={serial} port={port} label={label}
          level={level} onClose={() => setFull(false)} />
      )}
    </div>
  );
}

export default AudioMothStreamCard;
