// Auto arrange: a whole dashboard layout from the cards on a view and the
// screen's size. Pure (no DOM), so it can be tested on its own.
//
//   mains   [{ id, shape, extra?, stretch? }]  streams, stream groups and
//                            "main" cards, in view order: a card w wide is
//                            w / shape + extra tall (extra: a group's header,
//                            default the tile border); stretch = it can be
//                            given more height (AudioMoth plots), and takes
//                            what's left at the bottom of its column
//   panels  [{ id, type, h }] the other cards; h = the card's content height
//   box     { w, h }         the canvas
//
// Landscape: the mains are packed as large as they go (packMains) beside
// one or more columns of panels (as many as it takes to fit them without
// scrolling, up to 3 or while the mains keep 40% of the width). Width the
// mains leave unused goes to the panels (more columns, then wider ones), and
// room left under the mains takes panels from the end of the list.
// Portrait or narrow: the mains across the top, the panels in columns below.
//
// Returns { [id]: { x, y, width, maxHeight? } } (maxHeight on panels only:
// content-sized, capped to its column's room).

export const PANEL_ORDER = ["session", "health", "module-list", "protocol", "sync", "exports"];
const rank = (p) => {
  const i = PANEL_ORDER.indexOf(p.type);
  return i >= 0 ? i : PANEL_ORDER.length + (p.type === "sound" ? 0 : 1);
};

// Masonry of mains: for each column count, the widest width at which every
// card (at its shape) fits boxH. `shapes` are numbers (width / height) or
// { shape, extra }. { w, pos: [{x, y, h}], usedW, usedH } or null.
export function packMains(boxW, boxH, shapes, gap, chrome = 2) {
  const n = shapes.length;
  const hOf = (r, w) => (typeof r === "number" ? w / r + chrome : w / (r.shape || 16 / 9) + (r.extra ?? chrome));
  if (!boxW || !boxH || n < 1) return null;
  const place = (cols, w) => {
    const heights = new Array(cols).fill(0);
    const pos = shapes.map((r) => {
      const c = heights.indexOf(Math.min(...heights));
      const h = hOf(r, w);
      const p = { x: c * (w + chrome + gap), y: heights[c], h };
      heights[c] += h + gap;
      return p;
    });
    return { pos, tallest: Math.max(...heights) - gap, cols };
  };
  let best = null;
  for (let cols = 1; cols <= n; cols++) {
    let w = (boxW - gap * (cols - 1) - chrome * cols) / cols;
    if (w < 120) break;
    for (let i = 0; i < 12; i++) {
      const { tallest } = place(cols, w);
      if (tallest <= boxH) break;
      w *= Math.max(0.5, (boxH - 40) / tallest);
    }
    const res = place(cols, w);
    if (res.tallest <= boxH + 1 && (!best || w > best.w)) best = { w, ...res };
  }
  if (!best) return null;
  const w = Math.floor(best.w);
  const used = Math.min(best.cols, n);
  return { w, pos: best.pos, usedW: used * (w + chrome) + (used - 1) * gap, usedH: Math.ceil(best.tallest) };
}

// Panels into k columns of width colW, in order, each to the shortest
// column. { cols: [[{id, y, h}]], tallest }.
function stack(panels, k, gap, grip) {
  const cols = Array.from({ length: k }, () => []);
  const heights = new Array(k).fill(0);
  for (const p of panels) {
    const c = heights.indexOf(Math.min(...heights));
    cols[c].push({ id: p.id, y: heights[c], h: p.h });
    heights[c] += p.h + grip + gap;
  }
  return { cols, tallest: Math.max(0, ...heights) - gap };
}

export function autoArrange({ mains, panels, box, gap = 12, grip = 2, chrome = 2,
  panelW = 360, panelMinW = 260, panelMaxW = 480, panelCapH = 480, panelMinH = 120 }) {
  const W = Math.max(320, box.w);
  const H = Math.max(240, box.h);
  const out = {};
  const ordered = [...panels].map((p, i) => ({ ...p, i, h: Math.min(Math.max(40, p.h || 200), panelCapH) }))
    .sort((a, b) => rank(a) - rank(b) || a.i - b.i);
  const colW = Math.round(Math.min(panelW, Math.max(panelMinW, W * 0.3)));
  const shapes = mains.map((m) => ({ shape: m.shape || 16 / 9, extra: m.extra ?? chrome }));

  // A column that doesn't fit between top and bottom has its cards
  // shortened in proportion (each scrolls inside), none below panelMinH.
  const squeezed = (h, f) => Math.min(h, Math.max(panelMinH, Math.floor(h * f)));
  const placeCol = (col, x, w, top, bottom) => {
    const n = col.length;
    const free = bottom - top - n * grip - (n - 1) * gap;
    let f = 1;
    while (f > 0 && col.reduce((t, p) => t + squeezed(p.h, f), 0) > free) f -= 0.02;
    let y = top;
    for (const p of col) {
      const h = squeezed(p.h, Math.max(0, f));
      out[p.id] = { x: Math.round(x), y: Math.round(y), width: Math.round(w), maxHeight: h };
      y += h + grip + gap;
    }
  };
  // Each column's spare height (down to `bottom`) goes to the stretchy
  // cards in it, shared equally; the cards below them move down.
  const placeMains = (fit, x0, y0, bottom) => {
    const cols = new Map();
    mains.forEach((m, i) => {
      const key = Math.round(fit.pos[i].x);
      if (!cols.has(key)) cols.set(key, []);
      cols.get(key).push(i);
    });
    for (const idx of cols.values()) {
      idx.sort((a, b) => fit.pos[a].y - fit.pos[b].y);
      const last = fit.pos[idx[idx.length - 1]];
      const spare = Math.max(0, bottom - (y0 + last.y + last.h));
      const stretchy = idx.filter((i) => mains[i].stretch);
      const add = stretchy.length && spare > 8 ? Math.floor(spare / stretchy.length) : 0;
      let shift = 0;
      for (const i of idx) {
        const m = mains[i];
        const t = { x: Math.round(x0 + fit.pos[i].x), y: Math.round(y0 + fit.pos[i].y + shift), width: fit.w };
        if (add && m.stretch) { t.height = Math.round(fit.pos[i].h + add); shift += add; }
        out[m.id] = t;
      }
    }
  };

  // ── Portrait / narrow: mains on top, panels in columns below. ─────────
  if (W < 900 || H > W * 1.1) {
    const k = Math.max(1, Math.floor((W - gap + gap) / (colW + gap)));
    const w = Math.min(panelMaxW, (W - 2 * gap - (k - 1) * gap) / k);
    const s = stack(ordered, k, gap, grip);
    const bandH = ordered.length ? Math.min(s.tallest, H * 0.5) : 0;
    const fit = mains.length ? packMains(W - 2 * gap, H - bandH - 3 * gap, shapes, gap, chrome) : null;
    const top = fit ? gap + fit.usedH + gap : gap;
    if (fit) placeMains(fit, gap, gap, gap + fit.usedH);
    s.cols.forEach((col, c) => placeCol(col, gap + c * (w + gap), w, top, H - gap));
    return out;
  }

  // ── Landscape ─────────────────────────────────────────────────────────
  const room = H - 2 * gap;
  // Panel columns may take up to 65% of the width beside mains (the mains
  // keep at least 35%), all of it without.
  const maxK = (n) => Math.min(3, n, Math.max(1, Math.floor((W * (mains.length ? 0.65 : 1)) / (colW + gap))));
  // Columns for these panels: each count scored by the mains' share of the
  // screen plus half how well the panels fit (1 = no scrolling), so a
  // second column is opened when it costs the pictures less than squeezing
  // the cards would.
  const pickK = (list) => {
    if (!list.length) return 0;
    let best = null;
    for (let k = 1; k <= maxK(list.length); k++) {
      const lw = W - 2 * gap - k * (colW + gap);
      const f = mains.length ? packMains(lw, room, shapes, gap, chrome) : null;
      const area = f ? mains.reduce((t, m) => t + f.w * (f.w / (m.shape || 16 / 9)), 0) / (W * H) : 0;
      const st = stack(list, k, gap, grip);
      const tall = st.tallest;
      // Possible only if every column fits with its cards at their minimum.
      const fits = st.cols.every((c) => c.reduce((t, p) => t + Math.min(p.h, panelMinH) + grip + gap, -gap) <= room);
      const score = area + 0.5 * Math.min(1, room / Math.max(1, tall));
      if (mains.length && !f) continue;
      if (!best || (fits && !best.fits) || (fits === best.fits && score > best.score + 1e-6)) best = { k, score, fits };
    }
    return best ? best.k : 1;
  };

  let right = ordered;
  let below = [];
  let k = pickK(right);
  let fit = null;
  let leftW = W;
  for (let iter = 0; iter < 3; iter++) {
    k = pickK(right);
    leftW = W - 2 * gap - (k ? k * (colW + gap) : 0);
    fit = mains.length ? packMains(leftW, room, shapes, gap, chrome) : null;
    // Room under the mains: take panels from the end of the list while they
    // fit there (in columns of colW across the mains' width).
    const bandH = fit ? room - fit.usedH - gap : 0;
    const bandK = fit ? Math.floor((fit.usedW + gap) / (colW + gap)) : 0;
    if (!fit || bandH < panelMinH + grip || bandK < 1 || right.length === 0) break;
    const moved = [...below];
    const rest = [...right];
    while (rest.length > 1) {
      const cand = [rest[rest.length - 1], ...moved];
      if (stack(cand, bandK, gap, grip).tallest > bandH) break;
      moved.unshift(rest.pop());
    }
    if (moved.length === below.length) break;
    below = moved;
    right = rest;
  }

  // The last pass may have grown the mains: panels that no longer fit
  // under them go back to the side.
  if (below.length && fit) {
    const bandK = Math.max(1, Math.floor((fit.usedW + gap) / (colW + gap)));
    if (stack(below, bandK, gap, grip).tallest > room - fit.usedH - gap) {
      right = ordered;
      below = [];
      k = pickK(right);
      leftW = W - 2 * gap - k * (colW + gap);
      fit = mains.length ? packMains(leftW, room, shapes, gap, chrome) : null;
    }
  }
  const mainsW = fit ? fit.usedW : 0;
  // Under the mains: the band of cards if there is one, else the bottom.
  if (fit) placeMains(fit, gap, gap, below.length ? gap + fit.usedH : H - gap);
  if (below.length && fit) {
    const bandK = Math.max(1, Math.floor((fit.usedW + gap) / (colW + gap)));
    const bw = Math.min(panelMaxW, (fit.usedW - (bandK - 1) * gap) / bandK);
    const s = stack(below, bandK, gap, grip);
    const top = gap + fit.usedH + gap;
    s.cols.forEach((col, c) => placeCol(col, gap + c * (bw + gap), bw, top, H - gap));
  }
  if (right.length) {
    // Width the mains left unused: more columns (fewer rows each), then wider.
    const x0 = fit ? gap + mainsW + gap : gap;
    const spare = W - gap - x0;
    const kMax = Math.min(right.length, Math.max(k, Math.floor((spare + gap) / (colW + gap))));
    let kUse = k;
    while (kUse < kMax && stack(right, kUse, gap, grip).tallest > room * 0.75) kUse += 1;
    if (!fit) kUse = Math.max(kUse, Math.min(right.length, kMax));
    const w = Math.min(fit ? panelMaxW : panelMaxW * 1.2, (spare - (kUse - 1) * gap) / kUse);
    const s = stack(right, kUse, gap, grip);
    s.cols.forEach((col, c) => placeCol(col, x0 + c * (w + gap), w, gap, H - gap));
  }
  return out;
}
