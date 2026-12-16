import { useEffect, useRef } from "react";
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
const pct = (db) => Math.max(0, Math.min(100, ((Number(db) - DB_MIN) / -DB_MIN) * 100));
const meterClass = (db) => (db > -12 ? "hot" : db > -28 ? "warm" : "ok");

function AudioMothStreamCard({ module, serial, port = 8081 }) {
  const levels = useAudioLevels();
  const level = levels[`${module.id}:${serial}`];
  const label = module.config?.audiomoth_labels?.[serial] || level?.label || serial;
  const stale = isStale(level);
  const canvasRef = useRef(null);
  const plotRef = useRef(null);

  // The plot is rendered at this card's shape: report its size as it changes.
  useEffect(() => {
    if (!canvasRef.current) return undefined;
    const sub = subscribeAudioMoth(module, serial, canvasRef.current, { port, label });
    const el = plotRef.current;
    const ro = el ? new ResizeObserver(() => sub.resize(el.clientWidth, el.clientHeight)) : null;
    if (el) { ro.observe(el); sub.resize(el.clientWidth, el.clientHeight); }
    return () => { ro?.disconnect(); sub.unsubscribe(); };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [module.id, module.ip, serial, port]);

  const off = (module.config?.monitoring?.off ?? []).map(String).includes(String(serial));
  const fill = stale ? 0 : pct(level.level_db);
  const hold = stale ? 0 : pct(level.hold_db ?? level.peak_db);

  return (
    <div className="mjpeg-stream-card card am-card">
      <div className="mjpeg-stream-header">
        <span className="mjpeg-stream-label" title={`${module.name || module.id} · ${serial}`}>
          {label} <span className="am-card__module">· {module.name || module.id}</span>
        </span>
        <span className="am-card__db">
          {level?.clipping && !stale && <span className="am-tile__clip">CLIP</span>}
          {stale ? "" : `${Number(level.level_db).toFixed(0)} dBFS`}
        </span>
        <button type="button" className="mjpeg-restart-button"
          onClick={(e) => { e.stopPropagation(); reconnectAudioMoths(module.id); }}
          title="Restart stream" aria-label="Restart stream">⟳</button>
        <Link to={`/settings#${module.id}`} className="mjpeg-settings-button"
          title="Module settings" aria-label="Module settings"
          onClick={(e) => e.stopPropagation()}>⚙</Link>
      </div>
      <div className="am-meter am-card__meter">
        <div className={`am-meter__fill am-meter__fill--${meterClass(level?.level_db)}`} style={{ width: `${fill}%` }} />
        {hold > 0 && <div className="am-meter__hold" style={{ left: `${hold}%` }} />}
      </div>
      <div className="am-card__plot" ref={plotRef}>
        <canvas ref={canvasRef} width={16} height={4} role="img"
          aria-label={`${label} live plot`} onContextMenu={(e) => e.preventDefault()} />
        {module.status === "RECORDING" && <span className="mjpeg-rec-dot" title="Recording" />}
        {(off || stale) && (
          <div className="mjpeg-stream-restarting-overlay">
            <span>{off ? "Not monitored (Monitor tab)" : module.online === false ? "Module offline" : "No signal"}</span>
          </div>
        )}
      </div>
    </div>
  );
}

export default AudioMothStreamCard;
