// Snapping for dashboard tiles: an edge within SNAP_PX of another tile's
// edge (aligned with it, or GAP away from it) wins; otherwise the value
// rounds to the GRID. Pure functions, so they can be tested without a DOM.

export const GRID = 20;
export const SNAP_PX = 8;

const roundTo = (v, g) => Math.round(v / g) * g;

/** Nearest candidate to any of `edges` (moving-tile edge offsets from the
 *  value being solved), within SNAP_PX. Returns {value, line} or null.
 *  edges: [{offset, targets: [line positions]}]; value = line - offset. */
function nearest(value, edges) {
  let best = null;
  for (const { offset, targets } of edges) {
    for (const line of targets) {
      const d = Math.abs(value + offset - line);
      if (d <= SNAP_PX && (!best || d < best.d)) best = { d, value: line - offset, line };
    }
  }
  return best;
}

const xLines = (others, gap) => ({
  lefts: others.flatMap((o) => [o.x, o.x + o.w + gap]),     // where my left edge may sit
  rights: others.flatMap((o) => [o.x + o.w, o.x - gap]),    // where my right edge may sit
});
const yLines = (others, gap) => ({
  tops: others.flatMap((o) => [o.y, o.y + o.h + gap]),
  bottoms: others.flatMap((o) => [o.y + o.h, o.y - gap]),
});

/** Moving a w×h tile to (x, y): returns {x, y, guides: {v: [], h: []}}. */
export function snapMove(x, y, w, h, others, { gap = 12, grid = GRID } = {}) {
  const X = xLines(others, gap);
  const Y = yLines(others, gap);
  const sx = nearest(x, [{ offset: 0, targets: X.lefts }, { offset: w, targets: X.rights }]);
  const sy = nearest(y, [{ offset: 0, targets: Y.tops }, { offset: h, targets: Y.bottoms }]);
  return {
    x: Math.max(0, sx ? sx.value : roundTo(x, grid)),
    y: Math.max(0, sy ? sy.value : roundTo(y, grid)),
    guides: { v: sx ? [sx.line] : [], h: sy ? [sy.line] : [] },
  };
}

/** Resizing from the bottom-right corner of a tile at (x, y).
 *  Free: width and height independently (h = whole tile height; the caller
 *  converts). Aspect: `heightOf(width)` gives the whole tile height for a
 *  width; the nearer of a right-edge or bottom-edge snap decides the width.
 *  Returns {width, height, guides}. */
export function snapResize(x, y, width, height, others, { gap = 12, grid = GRID, heightOf } = {}) {
  const X = xLines(others, gap);
  const Y = yLines(others, gap);
  const right = nearest(x + width, [{ offset: 0, targets: X.rights }]);
  const bottom = nearest(y + height, [{ offset: 0, targets: Y.bottoms }]);
  if (heightOf) {
    // Aspect-locked: one degree of freedom (width).
    let wSnap = null;
    let guides = { v: [], h: [] };
    if (right && (!bottom || right.d <= bottom.d)) {
      wSnap = right.line - x; guides = { v: [right.line], h: [] };
    } else if (bottom) {
      // Invert heightOf (monotonic) by bisection on width.
      let lo = 1; let hi = 4 * Math.max(width, 100);
      for (let i = 0; i < 30; i++) {
        const mid = (lo + hi) / 2;
        if (y + heightOf(mid) < bottom.line) lo = mid; else hi = mid;
      }
      wSnap = Math.round((lo + hi) / 2); guides = { v: [], h: [bottom.line] };
    }
    const w = wSnap ?? roundTo(x + width, grid) - x;
    return { width: w, height: heightOf(w), guides };
  }
  return {
    width: right ? right.line - x : roundTo(x + width, grid) - x,
    height: bottom ? bottom.line - y : roundTo(y + height, grid) - y,
    guides: { v: right ? [right.line] : [], h: bottom ? [bottom.line] : [] },
  };
}
