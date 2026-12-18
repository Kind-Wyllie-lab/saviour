import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Link } from "react-router";
import { drawnSize, fitFeedUrl } from "/src/basic/utils/streamUrls";
import "/src/basic/components/MJPEGStreamCard/MJPEGStreamCard.css";
import "/src/basic/components/FullscreenVideo/FullscreenVideo.css";
import "./FitStreamCard.css";

// A dashboard card for a module whose monitor is drawn, not filmed (the TTL
// module's logic-analyser view): the picture is asked for at the card's own
// size (/video_feed/fit?w=&h=), so its text stays readable however the card
// is shaped, and the card resizes freely. Click for fullscreen, drawn at the
// screen's size. Reconnects (debounced) when the size moves by > 6 %.

const RETRY_MS = 2500;
const DEBOUNCE_MS = 400;
const r10 = (v) => Math.max(10, Math.round(v / 10) * 10);

function useFitSrc(module, port, boxRef) {
  const [size, setSize] = useState(null);
  const [key, setKey] = useState(() => Date.now());
  const [visible, setVisible] = useState(() => document.visibilityState === "visible");
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return undefined;
    let t = 0;
    const measure = () => {
      clearTimeout(t);
      t = setTimeout(() => {
        const d = drawnSize(el.clientWidth, el.clientHeight);
        const w = r10(d.w);
        const h = r10(d.h);
        setSize((cur) => (cur && Math.abs(cur.w - w) <= cur.w * 0.06
          && Math.abs(cur.h - h) <= cur.h * 0.06 ? cur : { w, h }));
      }, DEBOUNCE_MS);
    };
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    measure();
    return () => { clearTimeout(t); ro.disconnect(); };
  }, [boxRef]);
  useEffect(() => {
    const on = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", on);
    return () => document.removeEventListener("visibilitychange", on);
  }, []);
  const src = size && visible && module.ip
    ? fitFeedUrl(module, { port, w: size.w, h: size.h, key }) : "";
  return { src, retry: () => setKey(Date.now()) };
}

function FitImage({ module, port, className, onClick, alt }) {
  const boxRef = useRef(null);
  const { src, retry } = useFitSrc(module, port, boxRef);
  const timer = useRef(0);
  useEffect(() => () => clearTimeout(timer.current), []);
  return (
    <div className={className} ref={boxRef} onClick={onClick}>
      {src && (
        <img src={src} alt={alt} draggable={false}
          onError={() => { clearTimeout(timer.current); timer.current = setTimeout(retry, RETRY_MS); }} />
      )}
    </div>
  );
}

export default function FitStreamCard({ module, port, label }) {
  const [full, setFull] = useState(false);
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    if (!full) return undefined;
    const onKey = (e) => { if (e.key === "Escape") setFull(false); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [full]);
  return (
    <div className="mjpeg-stream-card card fit-card">
      <div className="mjpeg-stream-header">
        <span className="mjpeg-stream-label">{label}</span>
        <button type="button" className="mjpeg-restart-button"
          onClick={(e) => { e.stopPropagation(); setNonce((n) => n + 1); }}
          title="Restart stream" aria-label="Restart stream">⟳</button>
        <Link to={`/settings#${module.id}`} className="mjpeg-settings-button"
          title="Module settings" aria-label="Module settings"
          onClick={(e) => e.stopPropagation()}>⚙</Link>
      </div>
      <FitImage key={nonce} module={module} port={port} alt={label}
        className="fit-card__pic" onClick={() => setFull(true)} />
      {module.status === "RECORDING" && <span className="mjpeg-rec-dot" title="Recording" />}
      {full && createPortal(
        <div className="fullscreen-overlay fit-full">
          <FitImage module={module} port={port} alt={label} className="fit-full__pic" />
          <button type="button" className="fullscreen-close-btn" onClick={() => setFull(false)}
            aria-label="Close">✕</button>
        </div>,
        document.body,
      )}
    </div>
  );
}
