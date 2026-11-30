import React, { forwardRef, useCallback, useEffect, useRef } from "react";
import { streamsBlanked, useStreamsBlanked } from "/src/basic/utils/streamPrivacy";
import "./StreamImage.css";

/**
 * A camera stream or still frame painted onto a <canvas> instead of shown as
 * an <img>.
 *
 * Why: browser image tools (Edge Visual Search's hover button, "Search image
 * with Bing / Google Lens" in the right-click menu) attach to <img> elements
 * and upload the picture to an outside service. Frames from SAVIOUR cameras
 * show animals and researchers and must not leave the university network, so
 * nothing the user can hover or right-click here is an <img>.
 *
 * This is defence in depth, not a guarantee: a screen-region tool can still
 * capture the page. The real control is browser policy (Edge
 * `VisualSearchEnabled`, Chrome Lens policies) on viewing machines.
 *
 * How: a 1 px, invisible, pointer-events:none <img> still holds the
 * connection (MJPEG multipart or a still), so callers keep their ref /
 * onLoad / onError / reconnect logic unchanged: the forwarded ref is that
 * <img>. Its current frame is drawn onto the visible canvas, which takes
 * className, style, onClick and alt (as aria-label). `live` streams are
 * redrawn up to ~30 times a second; stills are drawn once per load.
 * Cross-origin frames taint the canvas, which only blocks reading its pixels
 * back; screenshots use the module's /snapshot.jpg, not this canvas.
 *
 * With `privacy.blank_streams_when_unfocused` on (default), the canvas is
 * cleared to black whenever the window loses focus and redrawn when it gets
 * it back (basic/utils/streamPrivacy.js explains why focus, not visibility).
 * The explicit clear matters: the draw loop only skips new frames, so the
 * last one would otherwise stay painted.
 */
const FRAME_MS = 33;

const StreamImage = forwardRef(function StreamImage(
  { src, alt = "", className = "", style, onLoad, onError, onClick, live = true, ...rest },
  ref,
) {
  const imgRef = useRef(null);
  const canvasRef = useRef(null);
  const blanked = useStreamsBlanked();

  const setImgRef = useCallback((el) => {
    imgRef.current = el;
    if (typeof ref === "function") ref(el);
    else if (ref) ref.current = el;
  }, [ref]);

  const draw = useCallback(() => {
    const img = imgRef.current;
    const canvas = canvasRef.current;
    if (!img || !canvas || !img.complete || !img.naturalWidth) return;
    if (streamsBlanked()) return;
    if (canvas.width !== img.naturalWidth || canvas.height !== img.naturalHeight) {
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
    }
    try {
      canvas.getContext("2d").drawImage(img, 0, 0);
    } catch {
      // A broken frame mid-reconnect; the next one draws.
    }
  }, []);

  useEffect(() => {
    if (!live) return undefined;
    let raf = 0;
    let last = 0;
    const tick = (t) => {
      if (t - last >= FRAME_MS) {
        last = t;
        draw();
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [live, draw]);

  // Window not in use: wipe the frame now. Back: stills need a redraw
  // (live streams pick up on the next animation frame anyway).
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    if (blanked) canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
    else draw();
  }, [blanked, draw]);

  // A new src (reconnect, new still) must not leave the old frame up
  // looking live; clear until the first frame of the new one.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (canvas) canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
  }, [src]);

  return (
    <>
      <img
        ref={setImgRef}
        src={src}
        alt=""
        aria-hidden="true"
        className="stream-image__source"
        draggable={false}
        onLoad={(e) => { draw(); onLoad?.(e); }}
        onError={onError}
      />
      <canvas
        ref={canvasRef}
        width={16}
        height={9}
        role="img"
        aria-label={alt}
        className={`stream-image${blanked ? " stream-image--blanked" : ""} ${className}`.trim()}
        style={style}
        onClick={onClick}
        onContextMenu={(e) => e.preventDefault()}
        {...rest}
      />
    </>
  );
});

export default StreamImage;
