import React, { useEffect, useRef } from "react";
import "./DraggableTile.css";
import { snapMove, snapResize } from "./snap";

const MIN_W = 160;
// A card's own title row is its drag handle (the grip pill then hides, see
// DraggableTile.css); its buttons, links and fields still work as usual.
const HANDLES = ".mjpeg-stream-header, .am-card__bar, .dcard__head, .hsw-header, .module-list-title";
const NOT_HANDLES = "button, a, select, input, textarea, label, [role=menu], [role=menuitem]";
const MIN_H = 48; // a thin AudioMoth strip; taller content scrolls

// A free-positioned dashboard tile. Two resize modes:
//   "aspect" (default) — height is always width / ratio, so a stream can't
//     be squashed; the bottom-right handle changes width only.
// Moving and resizing snap to other tiles' edges (aligned, or `gap` apart)
// and otherwise to a 20 px grid; hold Alt to place freely. `onGuides` gets
// the snapped lines ({v: [x…], h: [y…]}) while dragging, null after.
//   "both" — width and height resize independently. Until the user drags the
//     handle the tile has *no* fixed height and fits its content (no dead
//     space), capped by an optional `maxHeight` (the parent's estimate of
//     available room) so a long content-sized widget scrolls instead of
//     overflowing a short screen; once resized it becomes a fixed-height box
//     that scrolls regardless of maxHeight. Used for non-video widgets
//     (health summary, module list).
// Position/size are owned by the parent (persisted there); this just reports
// deltas via onChange({ x, y } | { width } | { width, height }).
export default function DraggableTile({
  x, y, width, height, maxHeight, ratio = 16 / 9, resize = "aspect", zIndex,
  bounds, onChange, onRemove, onAutoHeight, onActivate, children, tileId,
  gap = 12, onGuides, locked = false, selected = false, onSelectToggle,
}) {
  const rootRef = useRef(null);
  const onGuidesRef = useRef(onGuides);
  onGuidesRef.current = onGuides;
  // onChange is recreated on every parent render; keep the latest so a drag
  // that started a render ago still writes through to current state.
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const onAutoHeightRef = useRef(onAutoHeight);
  onAutoHeightRef.current = onAutoHeight;
  const bodyRef = useRef(null);

  const free = resize === "both";
  const hasFixedH = free && height != null;

  // While a "both" tile is content-sized, report its rendered height up so
  // the parent can stack the tile below it (used for the default layout).
  useEffect(() => {
    const el = bodyRef.current;
    if (hasFixedH || !el) return;
    // The content's own height, even while a maxHeight cap makes it scroll
    // (so the layout can tell how much room the card would like).
    const report = () => {
      const inner = el.firstElementChild;
      onAutoHeightRef.current?.(inner ? Math.max(inner.scrollHeight, inner.offsetHeight) : el.offsetHeight);
    };
    const ro = new ResizeObserver(report);
    ro.observe(el);
    if (el.firstElementChild) ro.observe(el.firstElementChild);
    report();
    return () => ro.disconnect();
  }, [hasFixedH]);

  const h = free
    ? (hasFixedH ? Math.max(MIN_H, Math.round(height)) : null)
    : Math.round(width / (ratio || 16 / 9));

  const startPointer = (mode) => (e) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const sx = e.clientX;
    const sy = e.clientY;
    const ox = x;
    const oy = y;
    const ow = width;
    const oh = h != null ? h : (bodyRef.current?.offsetHeight ?? 240);
    const bw = bounds?.width || 4000;
    const bh = bounds?.height || 4000;
    // Other tiles' rects, measured once at the start of the gesture.
    const root = rootRef.current;
    const others = root?.parentElement
      ? [...root.parentElement.querySelectorAll(":scope > .dash-tile")]
        .filter((el) => el !== root)
        .map((el) => ({ x: el.offsetLeft, y: el.offsetTop, w: el.offsetWidth, h: el.offsetHeight }))
      : [];
    const totalH0 = root?.offsetHeight ?? oh;
    const chrome = totalH0 - oh;            // grip (+ header) above the body
    const aspectChrome = totalH0 - ow / (ratio || 16 / 9);

    let moved = false;
    const move = (ev) => {
      const dx = ev.clientX - sx;
      const dy = ev.clientY - sy;
      if (!moved && Math.abs(dx) + Math.abs(dy) < 3) return; // a click, not a drag
      moved = true;
      const loose = ev.altKey;
      if (mode === "drag") {
        let nx = Math.min(Math.max(0, bw - 80), Math.max(0, ox + dx));
        let ny = Math.min(Math.max(0, bh - 60), Math.max(0, oy + dy));
        if (!loose) {
          const s = snapMove(nx, ny, ow, totalH0, others, { gap });
          nx = s.x; ny = s.y; onGuidesRef.current?.(s.guides);
        } else onGuidesRef.current?.(null);
        onChangeRef.current({ x: nx, y: ny });
      } else if (free) {
        let nw = Math.min(bw, Math.max(MIN_W, ow + dx));
        let nh = Math.max(MIN_H, oh + dy);
        if (!loose) {
          const s = snapResize(x, y, nw, nh + chrome, others, { gap });
          nw = Math.min(bw, Math.max(MIN_W, s.width));
          nh = Math.max(MIN_H, s.height - chrome);
          onGuidesRef.current?.(s.guides);
        } else onGuidesRef.current?.(null);
        onChangeRef.current({ width: nw, height: nh });
      } else {
        let nw = Math.min(bw, Math.max(MIN_W, ow + dx));
        if (!loose) {
          const heightOf = (w) => aspectChrome + w / (ratio || 16 / 9);
          const s = snapResize(x, y, nw, heightOf(nw), others, { gap, heightOf });
          nw = Math.min(bw, Math.max(MIN_W, s.width));
          onGuidesRef.current?.(s.guides);
        } else onGuidesRef.current?.(null);
        onChangeRef.current({ width: nw });
      }
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
      document.body.classList.remove("dash-tile-dragging");
      onGuidesRef.current?.(null);
      if (moved) {
        // The click that ends a drag must not open what it ended on (the
        // session card opens Recording, a camera picture goes fullscreen).
        const swallow = (ce) => { ce.stopPropagation(); ce.preventDefault(); };
        window.addEventListener("click", swallow, true);
        setTimeout(() => window.removeEventListener("click", swallow, true), 60);
      }
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
    document.body.classList.add("dash-tile-dragging");
  };

  return (
    <div
      ref={rootRef}
      className={`dash-tile${locked ? " dash-tile--locked" : ""}${selected ? " dash-tile--selected" : ""}`}
      data-tile-id={tileId}
      style={{ left: x, top: y, width, zIndex }}
      // Capture so it still fires when the grip/resize handlers stopPropagation.
      // Shift-click picks the card (for grouping) instead of moving it or
      // reaching its content.
      onPointerDownCapture={(e) => {
        if (e.shiftKey && onSelectToggle && !locked) {
          e.preventDefault();
          e.stopPropagation();
          onSelectToggle();
          return;
        }
        onActivate?.();
      }}
      onClickCapture={(e) => {
        if (e.shiftKey && onSelectToggle && !locked) { e.preventDefault(); e.stopPropagation(); }
      }}
      onPointerDown={(e) => {
        if (locked) return;
        const t = e.target;
        if (t.closest?.(HANDLES) && !t.closest(NOT_HANDLES)) startPointer("drag")(e);
      }}
    >
      {!locked && <div
        className="dash-tile__grip"
        onPointerDown={startPointer("drag")}
        title="Drag to move (snaps to other cards and the grid; hold Alt to place freely)"
      >
        <span aria-hidden="true">⠿⠿⠿</span>
      </div>}
      <div
        ref={bodyRef}
        className={`dash-tile__body${free ? " dash-tile__body--free" : ""}${hasFixedH ? " dash-tile__body--fixed" : ""}`}
        style={
          free
            ? (hasFixedH ? { height: h } : maxHeight ? { maxHeight } : undefined)
            : { "--tile-w": `${Math.round(width)}px`, "--tile-h": `${h}px` }
        }
      >
        {children}
      </div>
      {onRemove && !locked && (
        <button
          type="button"
          className="dash-tile__remove"
          aria-label="Remove this card"
          title="Remove this card from the view"
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => { e.stopPropagation(); onRemove(); }}
        >
          ✕
        </button>
      )}
      {!locked && <div
        className="dash-tile__resize"
        onPointerDown={startPointer("resize")}
        title={free ? "Drag to resize" : "Drag to resize (keeps aspect ratio)"}
      />}
    </div>
  );
}
