import { useMemo } from "react";
import { cueEnd, expand, highSpans, ledRange, ledRgbw } from "../../utils/sessionProtocol";
import { pinLabel } from "./pinNames";

// Expand a protocol for the designer and previews: its TTL part against one
// TTL module's Scheduled pins and its sound part against the sound module(s)
// in reach, merged into one result, shaped for ProtocolTimeline:
// { pins, result, rows, spans }. Shared by the designer and the card's
// read-only preview, so both show the same thing.

const UNKNOWN_LENGTH_S = 0.25; // how a sound of unknown length is drawn

const uniq = (xs) => [...new Set(xs)];

/** TTL + sound results as one: errors from either, both step lists. */
export function mergeResults(ttl, sound) {
  return {
    ok: ttl.ok && sound.ok,
    errors: uniq([...ttl.errors, ...sound.errors]),
    warnings: uniq([...ttl.warnings, ...sound.warnings]),
    edges: ttl.edges,
    cues: sound.cues,
    leds: ttl.leds ?? [],
    pins: ttl.pins,
    outputs: sound.outputs,
    strips: ttl.strips ?? [],
    endState: ttl.endState,
    durationS: Math.max(ttl.durationS, sound.durationS),
  };
}

/** An LED strip's timeline row: its label, else its name. */
export function ledRow(name, strip) {
  const label = strip?.label || name;
  const count = Number.isInteger(strip?.count) ? `${strip.count} LEDs` : null;
  return { key: `led:${name}`, label, sublabel: ["LED strip", label !== name ? name : null, count].filter(Boolean).join(" · ") };
}

/** Bars for LED cues: each lit range from its step to its duration's end,
 *  or (no duration) to the next step that changes any of those LEDs;
 *  filled with the colour it shows. Offs (a duration's end) draw nothing. */
export function ledSpans(leds, { durationS = 0, endState = "all_inactive" } = {}) {
  const spans = [];
  const overlaps = (a, b) => a.first <= (b.last ?? Infinity) && b.first <= (a.last ?? Infinity);
  leds.forEach((c, i) => {
    if (c.off) return;
    let end = c.until_s;
    if (end === null) {
      const next = leds.slice(i + 1).find((d) => d.strip === c.strip && d.t_s > c.t_s + 1e-9 && overlaps(c, d));
      end = next ? next.t_s : (endState === "all_inactive" ? durationS : null);
    }
    // The white element (RGBW strips) drawn as white added to the colour.
    const [r, g, b, w] = ledRgbw(c);
    const dark = r + g + b + w === 0;
    const colorDark = r + g + b === 0;
    const what = dark ? "Off"
      : [colorDark ? null : c.color, w > 0 ? `white ${Math.round((c.white ?? 0) * 100)} %` : null].filter(Boolean).join(" + ");
    spans.push({
      row: `led:${c.strip}`,
      start: c.t_s,
      end: end !== null && end <= c.t_s ? c.t_s + 1e-3 : end,
      color: `rgb(${Math.min(255, r + w)}, ${Math.min(255, g + w)}, ${Math.min(255, b + w)})`,
      label: `${what}${!dark && c.brightness < 1 ? ` at ${Math.round(c.brightness * 100)} %` : ""}, ${ledRange(c.first, c.last)} (step ${c.step})`,
      step: c.step,
    });
  });
  return spans;
}

/** Timeline rows and bars for a result: one row per pin, one per sound
 *  output, one per LED strip. strips: the TTL module's LED strips
 *  ({name: {count, label}}; protocolModules.ledStripsOf); stripRows: the
 *  strips that always get a row (used ones get one anyway). */
export function timelineOf(result, { pins = [], pinConfigs = null, soundModule = null, strips = null,
  stripRows = [] } = {}) {
  if (!result) return { rows: [], spans: [] };
  const pinRows = [...new Set([...pins, ...(result.pins ?? [])])].sort((a, b) => a - b).map((p) => {
    const label = pinLabel(pinConfigs, p);
    return { key: p, label: label ?? `GPIO ${p}`, sublabel: label ? `GPIO ${p}` : undefined, trace: true };
  });
  const outs = result.outputs ?? [];
  const soundRows = outs.map((o) => ({
    key: `snd:${o}`,
    label: outs.length > 1 || o > 1 ? `Sound ${o}` : "Sound",
    sublabel: soundModule ? `${soundModule.name} · ch ${2 * o - 1}-${2 * o}` : `ch ${2 * o - 1}-${2 * o}`,
  }));
  const edgeSpans = highSpans(result.edges ?? []).map((s) => ({
    row: s.pin,
    start: s.start,
    end: s.end === null && result.endState === "all_inactive" ? result.durationS : s.end,
    label: `${s.action} (step ${s.step})`,
    step: s.step,
  }));
  const cueSpans = (result.cues ?? []).map((c) => ({
    row: `snd:${c.output}`,
    start: c.t_s,
    end: c.length_s === null ? c.t_s + UNKNOWN_LENGTH_S : cueEnd(c),
    label: `${c.file} (step ${c.step})${c.length_s === null ? ", length unknown" : ""}`,
    step: c.step,
  }));
  const ledRows = [...new Set([...stripRows, ...(result.strips ?? [])])].sort()
    .map((n) => ledRow(n, strips?.[n]));
  const stripSpans = ledSpans(result.leds ?? [], result);
  const spans = [...edgeSpans, ...cueSpans, ...stripSpans];
  return { rows: [...pinRows, ...ledRows, ...soundRows], spans, bands: trialBands(spans) };
}

/** One band per trial of a repeat: steps "<block>.<trial>.<step>" grouped by
 *  block and trial, from the first start to the last end. [{ key, block,
 *  trial, start, end }], in time order. */
export function trialBands(spans) {
  const by = new Map();
  for (const s of spans) {
    const m = /^(\d+)\.(\d+)\./.exec(String(s.step ?? ""));
    if (!m) continue;
    const key = `${m[1]}.${m[2]}`;
    const end = s.end ?? s.start;
    const b = by.get(key);
    if (!b) by.set(key, { key, block: Number(m[1]), trial: Number(m[2]), start: s.start, end });
    else { b.start = Math.min(b.start, s.start); b.end = Math.max(b.end, end); }
  }
  return [...by.values()].sort((a, b) => a.start - b.start);
}

// soundModules: [{ id, name, files, outputs }] (protocolModules.soundModulesOf).
// With exactly one, sounds are checked against its files and outputs.
// scheduledPins null: check the design only, any pin allowed.
// rowPins: the pins that always get a timeline row (default: all of
// scheduledPins, which here means every pin steps may use); used pins get one
// anyway. ledStrips: the TTL module's LED strips ({name: {count, label,
// open}}, protocolModules.ledStripsOf), checked against when given;
// stripRows: strips that always get a row.
export default function useProtocolExpansion(protocol, scheduledPins, pinConfigs, moduleId, soundModules = [],
  rowPins = null, ledStrips = null, stripRows = null) {
  // Keyed on the contents: callers pass a fresh array every render.
  const pinsKey = [...(scheduledPins ?? [])].sort((a, b) => a - b).join(",");
  const pins = useMemo(() => (pinsKey ? pinsKey.split(",").map(Number) : []), [pinsKey]);
  const anyPin = scheduledPins === null;
  const soundKey = JSON.stringify(soundModules ?? []);
  const soundModule = useMemo(() => {
    const list = JSON.parse(soundKey);
    return list.length === 1 ? list[0] : null;
  }, [soundKey]);

  const stripsKey = ledStrips ? JSON.stringify(ledStrips) : null;
  const strips = useMemo(() => (stripsKey ? JSON.parse(stripsKey) : null), [stripsKey]);
  const result = useMemo(() => {
    if (!protocol) return null;
    // Every strip not known to be broken may be driven (ledCounts).
    const counts = strips ? Object.fromEntries(Object.entries(strips)
      .filter(([, s]) => s.open !== false).map(([n, s]) => [n, s.count ?? null])) : null;
    const ttl = expand(protocol, { moduleId, moduleType: "ttl", allowedPins: anyPin ? null : pins,
      ledStrips: counts });
    const sound = expand(protocol, {
      moduleType: "sound", moduleId: soundModule?.id ?? null,
      soundFiles: soundModule?.files ?? null, outputs: soundModule?.outputs ?? null,
      stretchable: soundModule?.recipes ?? null,
    });
    return mergeResults(ttl, sound);
  }, [protocol, moduleId, pins, anyPin, soundModule, strips]);

  const rowKey = rowPins ? [...rowPins].sort((a, b) => a - b).join(",") : null;
  const stripRowKey = JSON.stringify(stripRows ?? []);
  const { rows, spans, bands } = useMemo(
    () => timelineOf(result, {
      pins: rowKey === null ? pins : rowKey ? rowKey.split(",").map(Number) : [], pinConfigs, soundModule,
      strips, stripRows: JSON.parse(stripRowKey),
    }),
    [result, pins, rowKey, pinConfigs, soundModule, strips, stripRowKey]);

  return { pins, result, rows, spans, bands, soundModule };
}
