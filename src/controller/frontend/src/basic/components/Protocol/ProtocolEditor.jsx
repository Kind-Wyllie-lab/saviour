import { useEffect, useMemo, useRef, useState } from "react";
import ProtocolTimeline from "../ProtocolTimeline/ProtocolTimeline";
import { fmtTime, stepPins } from "../../utils/sessionProtocol";
import useProtocolExpansion from "./useProtocolExpansion";
import { pinLabel, pinName } from "./pinNames";
import { EMPTY_PROTOCOL, normaliseProtocol, usedOutputs } from "./protocolLibrary";
import "./ProtocolEditor.css";

// A session protocol's steps as a table, checked as you type by the same
// expansion the module runs (sessionProtocol.js, the twin of
// src/shared/session_protocol.py), with a timeline preview. Used in the
// Protocol designer modal on a library protocol (ProtocolDesigner.jsx).
//
// The protocol names the lines and sound outputs it uses (`outputs`); the
// table groups steps by line, numbered per line, and repeats are trial
// blocks with each line's steps inside. A step is on one line (a protocol
// with params.pins is split on load, normaliseProtocol); a repeat inside a
// trial block is edited in the JSON view.

const ACTION_LABELS = { set: "Set level", pulse: "Single pulse", train: "Pulse train", square: "Square wave", play: "Play sound", leds: "Light LEDs", flash: "Flash", repeat: "Repeat" };

// sound: { modules: [{ id, name, files, outputs }] } -- the sound modules in
// reach; files and outputs offered to a play step come from the one it names
// (or, untagged, from all of them).
function soundChoices(sound, moduleId) {
  const mods = sound?.modules ?? [];
  const chosen = moduleId ? mods.filter((m) => m.id === moduleId) : mods;
  const files = [...new Set(chosen.flatMap((m) => Object.keys(m.files ?? {})))].sort();
  const known = chosen.map((m) => m.outputs).filter(Boolean);
  // Untagged plays run on every sound module: offer what they all have.
  const outputs = known.length ? (moduleId ? Math.max(...known) : Math.min(...known)) : 4;
  return { files, outputs, lengths: Object.assign({}, ...chosen.map((m) => m.files ?? {})) };
}

// { pin } for one pin, { pins } for several: older protocols and the JSON
// view stay readable, and one-pin steps keep their old shape.
function pinParams(pins) {
  const list = (pins ?? []).filter((p) => p !== undefined && p !== null);
  return list.length > 1 ? { pins: list } : { pin: list[0] };
}

function defaultParams(action, pins, sound) {
  switch (action) {
    case "play": return { file: soundChoices(sound).files[0] ?? "", output: 1 };
    case "set": return { ...pinParams(pins), level: "high" };
    case "pulse": return { ...pinParams(pins), width_s: 0.05 };
    case "train": return { ...pinParams(pins), rate_hz: 10, width_s: 0.02, count: 10 };
    case "square": return { ...pinParams(pins), rate_hz: 5, duty: 0.5, duration_s: 10 };
    // pins: the strip's name, for an LED step.
    case "leds": return { strip: pins?.[0], color: "#ffffff", duration_s: 1 };
    case "flash": return { strip: pins?.[0], color: "#ffffff", rate_hz: 2, duty: 0.5, duration_s: 5 };
    default: return {};
  }
}

function newStep(action, pins, atS = 0, sound = null) {
  if (action === "repeat") {
    // A repeat starts with one step: a pulse, or a sound when there's no pin.
    const inner = (pins ?? []).some((p) => p !== undefined) || !(sound?.modules ?? []).length ? "pulse" : "play";
    return {
      at_s: atS, action: "repeat", times: 5, every_s: 10, jitter_s: [0, 0],
      steps: [{ at_s: 0, action: inner, params: defaultParams(inner, pins, sound) }],
    };
  }
  return { at_s: atS, action, params: defaultParams(action, pins, sound) };
}

// Switch a repeat block between regular gaps (every_s + jitter_s) and
// random placement within a window (spread_s + min_gap_s, optional
// max_gap_s), keeping the overall length about the same.
function toSpacing(step, mode) {
  // eslint-disable-next-line no-unused-vars -- dropping the other mode's keys
  const { every_s, jitter_s, spread_s, min_gap_s, max_gap_s, ...rest } = step;
  const gaps = Math.max((Number(step.times) || 1) - 1, 1);
  if (mode === "spread") {
    if (spread_s !== undefined) return step;
    const every = Number(every_s) || 10;
    return { ...rest, spread_s: Math.round(every * gaps), min_gap_s: Math.round(every / 2) };
  }
  if (every_s !== undefined) return step;
  const every = Math.round((Number(spread_s) || 10) / gaps) || 10;
  return { ...rest, every_s: Math.max(every, Number(min_gap_s) || 0), jitter_s: [0, 0] };
}

// Keep what the user typed when it isn't a number yet ("" or "0."), so the
// validation can say so instead of the field snapping back.
const numOrRaw = (raw, int = false) => {
  if (raw === "") return "";
  const v = int ? Number(raw) : parseFloat(raw);
  return Number.isNaN(v) ? raw : v;
};

function NumField({ label, value, onChange, int = false, unit, min = 0, width = "5.5em", title, placeholder }) {
  return (
    <label className="pe-field" title={title}>
      <span className="pe-field-label">{label}</span>
      <input
        type="number"
        min={min}
        step={int ? 1 : "any"}
        placeholder={placeholder}
        value={value ?? ""}
        style={{ width }}
        onChange={(e) => onChange(numOrRaw(e.target.value, int))}
      />
      {unit && <span className="pe-unit">{unit}</span>}
    </label>
  );
}

// A play step's fields: which sound module (when there are several), file,
// output, and optional volume and length (blank = the module's setting /
// the whole file).
// fixedOutput: the output is the line the step sits on, so no picker.
function PlayFields({ step, sound, onChange, fixedOutput = false }) {
  const params = step.params ?? {};
  const mods = sound?.modules ?? [];
  const { files, outputs, lengths } = soundChoices(sound, step.module);
  const setParam = (k, v) => {
    const next = { ...params };
    if (v === "" || v === undefined || v === null) delete next[k];
    else next[k] = v;
    onChange({ ...step, params: next });
  };
  const setModule = (id) => {
    // eslint-disable-next-line no-unused-vars -- dropping the key
    const { module, ...rest } = step;
    onChange(id ? { ...rest, module: id } : rest);
  };
  const outputList = Array.from({ length: Math.max(outputs, Number(params.output) || 1) }, (_, i) => i + 1);
  const len = lengths[params.file];
  // Built sounds stretch to the step's length; recordings stop at their end.
  const chosen = step.module ? mods.filter((m) => m.id === step.module) : mods;
  const stretch = chosen.length > 0 && chosen.every((m) => (m.recipes ?? []).includes(params.file));
  const recipeMax = Math.min(...chosen.map((m) => m.recipeMax || 300), 300);
  const over = !stretch && typeof len === "number" && Number(params.duration_s) > len + 1e-6;
  return (
    <>
      {mods.length > 1 && (
        <label className="pe-field">
          <span className="pe-field-label">On</span>
          <select value={step.module ?? ""} onChange={(e) => setModule(e.target.value)}>
            <option value="">Every sound module</option>
            {mods.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
            {step.module && !mods.some((m) => m.id === step.module) && (
              <option value={step.module}>{step.module} (not in reach)</option>
            )}
          </select>
        </label>
      )}
      <label className="pe-field" title={typeof len === "number" ? `${len.toFixed(3)} s long` : undefined}>
        <span className="pe-field-label">Sound</span>
        <select value={params.file ?? ""} onChange={(e) => setParam("file", e.target.value)}>
          {!files.includes(params.file) && (
            <option value={params.file ?? ""}>{params.file ? `${params.file} (not on the module)` : "—"}</option>
          )}
          {files.map((f) => (
            <option key={f} value={f}>
              {f}{typeof lengths[f] === "number" ? ` (${lengths[f].toFixed(lengths[f] < 10 ? 2 : 0)} s)` : ""}
            </option>
          ))}
        </select>
      </label>
      {!fixedOutput && <label className="pe-field" title="Stereo output: 1 = channels 1-2, 2 = 3-4, …">
        <span className="pe-field-label">Output</span>
        <select value={params.output ?? 1} onChange={(e) => setParam("output", Number(e.target.value))}>
          {outputList.map((o) => <option key={o} value={o}>{o}{o > outputs ? " (not on the card)" : ""}</option>)}
        </select>
      </label>}
      <NumField label="Volume" value={params.volume} width="4.5em" placeholder="module"
        title="Gain factor (1 = the file as recorded); blank uses the module's volume setting"
        onChange={(v) => setParam("volume", v)} />
      <NumField label="Length" unit="s" value={params.duration_s} width="5em" placeholder="whole"
        title={stretch ? `A built sound: rendered at this length, up to ${recipeMax} s; blank plays its 1 s library copy`
          : "Cut the sound to this many seconds; blank plays the whole file"}
        onChange={(v) => setParam("duration_s", v)} />
      <span className={`pe-hint-inline${over ? " pe-hint-inline--warn" : ""}`}>
        {stretch ? `any length up to ${recipeMax} s`
          : typeof len === "number" ? `${over ? "⚠ " : ""}max ${len.toFixed(len < 10 ? 2 : 0)} s (the recording)` : ""}
      </span>
    </>
  );
}


// An LED step's fields: colour, white (RGBW strips, or a step that already
// sets it), brightness, which LEDs (blank = the whole strip) and how long
// (blank = until another step changes them). strip: the track ({ count, rgbw }).
function LedFields({ step, strip, onChange, flash = false }) {
  const p = step.params ?? {};
  const setParam = (k, v) => {
    const next = { ...p };
    if (v === "" || v === undefined || v === null) delete next[k];
    else next[k] = v;
    onChange({ ...step, params: next });
  };
  const color = /^#[0-9a-fA-F]{6}$/.test(p.color ?? "") ? p.color.toLowerCase() : "#ffffff";
  const pct = p.brightness === undefined ? 100 : Math.round(Number(p.brightness) * 1000) / 10;
  const whitePct = p.white === undefined ? "" : Math.round(Number(p.white) * 1000) / 10;
  const showWhite = !!strip?.rgbw || (p.white !== undefined && Number(p.white) !== 0);
  return (
    <>
      <label className="pe-field" title="The colour the LEDs light in">
        <span className="pe-field-label">Colour</span>
        <input type="color" className="pe-color" value={color} onChange={(e) => setParam("color", e.target.value)} />
      </label>
      {showWhite && (
        <NumField label="White" unit="%" value={Number.isFinite(whitePct) ? whitePct : p.white} width="4.5em" placeholder="0"
          title={strip?.rgbw ? "The RGBW strip's white element, scaled by brightness like the colour"
            : "This strip isn't RGBW, so white is ignored"}
          onChange={(v) => setParam("white", v === "" || !Number.isFinite(Number(v)) ? v : Math.round(Number(v) * 10) / 1000)} />
      )}
      <NumField label="Brightness" unit="%" value={Number.isFinite(pct) ? pct : p.brightness} width="4.5em"
        title="Scales the colour. Anything below full (100 %, or a channel below 255) is made by the LEDs' own PWM, which can flicker or band on camera at short exposures"
        onChange={(v) => setParam("brightness", v === "" || !Number.isFinite(Number(v)) ? v : Math.round(Number(v) * 10) / 1000)} />
      <NumField label="LEDs" int min={1} value={p.first} width="4em" placeholder="1"
        title="First LED, counted from 1 at the data input end" onChange={(v) => setParam("first", v)} />
      <NumField label="to" int min={1} value={p.last} width="4em"
        placeholder={Number.isInteger(strip?.count) ? String(strip.count) : "end"}
        title="Last LED (inclusive); blank = to the end of the strip" onChange={(v) => setParam("last", v)} />
      {flash ? (
        <>
          <NumField label="Frequency" unit="Hz" value={p.rate_hz} width="4.5em"
            title="Flashes per second" onChange={(v) => setParam("rate_hz", v)} />
          <DutyCycle params={p} onDuty={(d) => setParam("duty", d)}
            title="The share of each cycle the LEDs are lit (50 % = on and off for equal times)" />
          <TrainLength params={p} unit="flashes" onParams={(params) => onChange({ ...step, params })} />
        </>
      ) : (
        <>
          <NumField label="For" unit="s" value={p.duration_s} width="5em" placeholder="0"
            title="Turn these LEDs off again after this long; 0 or blank = until another step changes them"
            onChange={(v) => setParam("duration_s", v)} />
          {!(Number(p.duration_s) > 0) && <span className="pe-hint-inline">until changed</span>}
        </>
      )}
    </>
  );
}

// True when some repeat block draws random gaps (jitter upper bound > 0):
// only then does the seed change anything.
function usesJitter(steps) {
  return (steps ?? []).some((s) => s && s.action === "repeat"
    && ((Number(s.jitter_s?.[1]) || 0) > 0 || "spread_s" in s || usesJitter(s.steps)));
}


// Which line a step is on: "ttl:<pin>" or "snd:<output>"; null for a repeat
// (a trial block) or anything the table can't place.
function trackOf(step) {
  if (!step || typeof step !== "object") return null;
  if (step.action === "play") return `snd:${Number(step.params?.output) || 1}`;
  if (LED_ACTIONS.includes(step.action)) {
    const p = step.params ?? {};
    const strips = Array.isArray(p.strips) ? p.strips : [p.strip];
    return strips.length === 1 && typeof strips[0] === "string" ? `led:${strips[0]}` : null;
  }
  if (TTL_ACTIONS.includes(step.action)) {
    const pins = stepPins(step);
    return pins.length === 1 ? `ttl:${pins[0]}` : null;
  }
  return null;
}

const TTL_ACTIONS = ["set", "pulse", "train", "square"];
const LED_ACTIONS = ["leds", "flash"];
// The light settings a step keeps when it switches between Light and Flash.
const LIGHT_KEYS = ["strip", "strips", "color", "white", "brightness", "first", "last"];

// Sound output n is a stereo pair: channels 2n-1 and 2n (sound_hardware.py).
const chans = (o) => `${2 * o - 1}-${2 * o}`;

// The rows of the table and timeline: [{ key, kind, n, label, sub }].
// ledStrips: the TTL module's strips ({ name: { count, label } }).
function tracksFor(outputs, pinConfigs, ledStrips) {
  return [
    ...outputs.ttl.map((p) => {
      const label = pinLabel(pinConfigs, p);
      return { key: `ttl:${p}`, kind: "ttl", n: p, label: label ?? `GPIO ${p}`, sub: label ? `GPIO ${p}` : "TTL line" };
    }),
    ...(outputs.leds ?? []).map((n) => {
      const st = ledStrips?.[n];
      const label = st?.label || n;
      return { key: `led:${n}`, kind: "led", n, label, count: st?.count ?? null, rgbw: !!st?.rgbw,
        sub: ["LED strip", label !== n ? n : null,
          Number.isInteger(st?.count) ? `${st.count} ${st.rgbw ? "RGBW " : ""}LEDs` : null].filter(Boolean).join(" · ") };
    }),
    ...outputs.sound.map((o) => ({ key: `snd:${o}`, kind: "snd", n: o, label: `Sound ${o}`, sub: `stereo output ${o} · channels ${chans(o)}` })),
  ];
}

// Names for step paths ("0", "2.*.1") as the table numbers them: per line,
// and per line inside each trial block. Used to reword the checker's
// messages and the timeline's tooltips.
function stepNames(steps, tracks) {
  const label = Object.fromEntries(tracks.map((t) => [t.key, t.label]));
  const names = {};
  const name = (list, prefix, before) => {
    const count = {};
    list.forEach((s, i) => {
      const k = trackOf(s);
      const path = prefix === null ? String(i) : `${prefix}.*.${i}`;
      if (k) {
        count[k] = (count[k] ?? 0) + 1;
        names[path] = `${before}${label[k] ?? k} step ${count[k]}`;
      }
    });
  };
  name(steps, null, "");
  let b = 0;
  steps.forEach((s, i) => {
    if (s?.action !== "repeat") return;
    b += 1;
    names[String(i)] = `trial block ${b}`;
    name(s.steps ?? [], String(i), `trial block ${b}, `);
  });
  return names;
}

// The expander writes a step in a trial as "<block>.<trial>.<step>" (trial
// from 0); "<block>.*.<step>" means every trial.
const renameSteps = (msg, names) =>
  msg.replace(/\bstep (\d+)(?:\.(\d+|\*)\.(\d+))?(?![.\d])/g, (m, top, trial, inner) => {
    if (inner === undefined) return names[top] ?? m;
    const name = names[`${top}.*.${inner}`];
    if (!name) return m;
    return trial === "*" ? name : `${name} (trial ${Number(trial) + 1})`;
  });

// Lines on the TTL module in another mode: not usable here, drawn on the
// timeline for reference. Returns { rows, spans }.
const REF_MODES = {
  experiment_start: "experiment start",
  experiment_marker: "experiment marker",
  experiment_clock: "experiment clock",
  pseudorandom: "pseudorandom sync",
  interval_pulse: "interval pulses",
};
function referenceLines(pinConfigs) {
  const rows = [];
  const spans = [];
  for (const [p, c] of Object.entries(pinConfigs ?? {}).sort((a, b) => Number(a[0]) - Number(b[0]))) {
    const mode = c?.mode;
    if (!REF_MODES[mode]) continue;
    const key = `ref:${p}`;
    const label = pinLabel(pinConfigs, Number(p)) ?? `GPIO ${p}`;
    // A clock or random sync train is drawn as a labelled block (too dense
    // for a line); the rest as a high/low trace like the protocol's lines.
    rows.push({ key, label, sublabel: REF_MODES[mode], ref: true,
      trace: mode !== "experiment_clock" && mode !== "pseudorandom" });
    const num = (v, d) => (Number.isFinite(Number(v)) && v !== "" && v !== null ? Number(v) : d);
    if (mode === "experiment_start") {
      const t = num(c.delay_s, 0.001);
      spans.push({ row: key, start: t, end: t + num(c.pulse_duration_s, 0.02), label: "experiment start pulse", ref: true });
    } else if (mode === "interval_pulse" && num(c.repeat_count, 0) > 0 && num(c.repeat_count, 0) <= 2000) {
      const every = num(c.interval_s, 120);
      const w = num(c.pulse_duration_s, 0.02);
      for (let i = 0; i < num(c.repeat_count, 0); i += 1) {
        spans.push({ row: key, start: i * every, end: i * every + w, label: `interval pulse ${i + 1}`, ref: true });
      }
    } else {
      const what = mode === "experiment_marker"
        ? "active for the whole recording"
        : mode === "experiment_clock"
        ? `clock: ${num(c.period, 1)} s period, ${Math.round(num(c.duty_cycle, 0.75) * 100)} % high, for the whole recording`
        : mode === "pseudorandom"
          ? `random sync pulses ${num(c.min_interval, 0.1)}-${num(c.max_interval, 1)} s apart, for the whole recording`
          : "pulses for the whole recording";
      spans.push({ row: key, start: 0, end: null, label: what, ref: true });
    }
  }
  return { rows, spans };
}

// One step on a line: number, start time, what it does. The line itself
// (pin, sound output) is implied by the group it sits in.
// A square wave's duty cycle: the share of each cycle it's on (duty, 0-1),
// entered as a %; 50 % unless changed.
function DutyCycle({ params, onDuty, title }) {
  const duty = params.duty === undefined ? 50 : Math.round(Number(params.duty) * 1000) / 10;
  return (
    <NumField label="On" unit="%" value={Number.isFinite(duty) ? duty : params.duty} width="4em"
      title={title ?? "Duty cycle: the share of each cycle the line is on (50 % = an even square wave)"}
      onChange={(v) => onDuty(v === "" || !Number.isFinite(Number(v)) ? v : Math.round(Number(v) * 10) / 1000)} />
  );
}

// A pulse train runs for a number of pulses (count) or for a time
// (duration_s: every pulse that starts within it).
function TrainLength({ params, onParams, unit = "pulses" }) {
  const byTime = "duration_s" in params;
  const rate = Number(params.rate_hz);
  const pulses = byTime && rate > 0 && Number(params.duration_s) > 0
    ? Math.max(1, Math.ceil(Number(params.duration_s) * rate - 1e-9)) : null;
  const switchTo = (mode) => {
    // eslint-disable-next-line no-unused-vars -- dropping the other way's key
    const { count, duration_s, ...rest } = params;
    if (mode === "time") {
      const d = rate > 0 && Number(count) > 0 ? Math.round((Number(count) / rate) * 1000) / 1000 : 1;
      onParams({ ...rest, duration_s: d });
    } else {
      onParams({ ...rest, count: pulses ?? 10 });
    }
  };
  return (
    <>
      <label className="pe-field">
        <span className="pe-field-label">For</span>
        <select value={byTime ? "time" : "count"} onChange={(e) => switchTo(e.target.value)}>
          <option value="count">{unit === "cycles" ? "Cycles" : unit === "flashes" ? "Flashes" : "Repeats"}</option>
          <option value="time">Duration</option>
        </select>
      </label>
      {byTime ? (
        <>
          <NumField label="" unit="s" value={params.duration_s} width="4.5em"
            title={`Every one of the ${unit} that starts within this time`}
            onChange={(v) => onParams({ ...params, duration_s: v })} />
          {pulses !== null && <span className="pe-unit" title={`${unit} in this step`}>= {pulses} {unit}</span>}
        </>
      ) : (
        <NumField label="" unit={unit} int min={1} value={params.count} width="4.5em"
          onChange={(v) => onParams({ ...params, count: v })} />
      )}
    </>
  );
}

function StepLine({ step, num, track, sound, inBlock, onChange, onRemove }) {
  const action = step?.action;
  const set = (patch) => onChange({ ...step, ...patch });
  const setParam = (k, v) => onChange({ ...step, params: { ...(step.params ?? {}), [k]: v } });
  return (
    <div className="pe-step">
      <div className="pe-step-main">
        <span className="pe-path" title={`${track.label} step ${num}`}>{num}</span>
        <NumField label="At" unit="s" value={step.at_s} onChange={(v) => set({ at_s: v })}
          title={inBlock ? "Seconds from the start of each trial" : "Seconds from session start"} />
        {track.kind === "ttl" && (
          <label className="pe-field">
            <span className="pe-field-label">Action</span>
            <select value={action ?? ""}
              onChange={(e) => onChange(newStep(e.target.value, [track.n], step?.at_s ?? 0, sound))}>
              {TTL_ACTIONS.map((a) => <option key={a} value={a}>{ACTION_LABELS[a]}</option>)}
            </select>
          </label>
        )}
        {track.kind === "led" && (
          <label className="pe-field">
            <span className="pe-field-label">Action</span>
            <select value={action ?? ""}
              onChange={(e) => {
                const next = newStep(e.target.value, [track.n], step?.at_s ?? 0, sound);
                const keep = Object.fromEntries(LIGHT_KEYS.filter((k) => k in (step.params ?? {}))
                  .map((k) => [k, step.params[k]]));
                onChange({ ...next, params: { ...next.params, ...keep } });
              }}>
              {LED_ACTIONS.map((a) => <option key={a} value={a}>{ACTION_LABELS[a]}</option>)}
            </select>
          </label>
        )}
        {action === "set" && (
          <>
            <label className="pe-field">
              <span className="pe-field-label">Level</span>
              <select value={step.params?.level ?? ""} onChange={(e) => setParam("level", e.target.value)}>
                <option value="high">High (active)</option>
                <option value="low">Low (inactive)</option>
              </select>
            </label>
            <NumField label="For" unit="s" value={step.params?.duration_s} width="5em" placeholder="0"
              title="Hold the level this long, then switch to the other level; 0 or blank = until another step changes it"
              onChange={(v) => {
                // eslint-disable-next-line no-unused-vars -- blank drops the key
                const { duration_s, ...rest } = step.params ?? {};
                onChange({ ...step, params: v === "" ? rest : { ...rest, duration_s: v } });
              }} />
            {!(Number(step.params?.duration_s) > 0) && <span className="pe-hint-inline">indefinite</span>}
          </>
        )}
        {action === "pulse" && (
          <NumField label="Width" unit="s" value={step.params?.width_s} onChange={(v) => setParam("width_s", v)} />
        )}
        {action === "train" && (
          <>
            <NumField label="Rate" unit="Hz" value={step.params?.rate_hz} onChange={(v) => setParam("rate_hz", v)} width="4.5em" />
            <NumField label="Width" unit="s" value={step.params?.width_s} onChange={(v) => setParam("width_s", v)} width="4.5em"
              title="How long each pulse lasts" />
            <TrainLength params={step.params ?? {}} onParams={(params) => onChange({ ...step, params })} />
          </>
        )}
        {action === "square" && (
          <>
            <NumField label="Frequency" unit="Hz" value={step.params?.rate_hz} onChange={(v) => setParam("rate_hz", v)} width="4.5em"
              title="Cycles per second" />
            <DutyCycle params={step.params ?? {}} onDuty={(d) => setParam("duty", d)} />
            <TrainLength params={step.params ?? {}} unit="cycles" onParams={(params) => onChange({ ...step, params })} />
          </>
        )}
        {action === "play" && <PlayFields step={step} sound={sound} onChange={onChange} fixedOutput />}
        {LED_ACTIONS.includes(action) && <LedFields step={step} strip={track} onChange={onChange} flash={action === "flash"} />}
        <button type="button" className="pe-remove" onClick={onRemove} title="Remove step">✕</button>
      </div>
    </div>
  );
}

// A trial block's own settings: start, trials, spacing.
function BlockFields({ step, onChange }) {
  const set = (patch) => onChange({ ...step, ...patch });
  return (
    <div className="pe-block-fields">
      <NumField label="Starts at" unit="s" value={step.at_s} onChange={(v) => set({ at_s: v })}
        title="Seconds from session start to the first trial" />
      <NumField label="Trials" int min={1} value={step.times} onChange={(v) => set({ times: v })} width="4.5em" />
      <label className="pe-field">
        <span className="pe-field-label">Spacing</span>
        <select value={"spread_s" in step ? "spread" : "regular"}
          onChange={(e) => onChange(toSpacing(step, e.target.value))}>
          <option value="regular">Regular gaps</option>
          <option value="spread">Random</option>
        </select>
      </label>
      {"spread_s" in step ? (
        <>
          <NumField label="Within" unit="s" value={step.spread_s} onChange={(v) => set({ spread_s: v })} width="5.5em"
            title="Every trial starts within this many seconds of the block's start, at random times" />
          <NumField label="Min gap" unit="s" value={step.min_gap_s ?? 0} onChange={(v) => set({ min_gap_s: v })} width="5em"
            title="Shortest time from one trial's start to the next" />
          <NumField label="Max gap" unit="s" value={step.max_gap_s} width="5em" placeholder="none"
            title="Longest time from one trial's start to the next. Blank: no limit."
            onChange={(v) => {
              if (v === "") {
                // eslint-disable-next-line no-unused-vars -- dropping the key
                const { max_gap_s, ...rest } = step;
                onChange(rest);
              } else set({ max_gap_s: v });
            }} />
        </>
      ) : (
        <>
          <NumField label="Every" unit="s" value={step.every_s} onChange={(v) => set({ every_s: v })} width="5.5em"
            title="Gap from one trial's start to the next, before jitter" />
          <NumField label="+ jitter" value={step.jitter_s?.[0]} width="4.5em"
            title="Extra random gap per trial, drawn between these two values"
            onChange={(v) => set({ jitter_s: [v, step.jitter_s?.[1] ?? 0] })} />
          <NumField label="to" unit="s" value={step.jitter_s?.[1]} width="4.5em"
            onChange={(v) => set({ jitter_s: [step.jitter_s?.[0] ?? 0, v] })} />
        </>
      )}
    </div>
  );
}

const fmtS = (v) => {
  const n = Number(v);
  return Number.isFinite(n) ? `${Math.round(n * 1000) / 1000} s` : `${v ?? "?"} s`;
};

// One line of plain words for a step: "Single pulse 0.05 s".
function stepSummary(step) {
  const p = step?.params ?? {};
  const len = "duration_s" in p ? `for ${fmtS(p.duration_s)}` : p.count !== undefined ? `× ${p.count}` : "";
  switch (step?.action) {
    case "set": return `Set ${p.level === "low" ? "low" : "high"}${Number(p.duration_s) > 0 ? ` for ${fmtS(p.duration_s)}` : ""}`;
    case "pulse": return `Single pulse ${fmtS(p.width_s)}`;
    case "train": return `Pulse train ${p.rate_hz} Hz, ${fmtS(p.width_s)} wide ${len}`;
    case "square": return `Square wave ${p.rate_hz} Hz, ${Math.round((p.duty ?? 0.5) * 100)} % on ${len}`;
    case "play": return `Play ${p.file || "(no sound picked)"}${Number(p.duration_s) > 0 ? ` for ${fmtS(p.duration_s)}` : ""}`;
    case "leds": return `Light${Number(p.duration_s) > 0 ? ` for ${fmtS(p.duration_s)}` : " until changed"}`;
    case "flash": return `Flash ${p.rate_hz} Hz ${len}`;
    default: return String(step?.action ?? "step");
  }
}

// What a new step on *track* looks like.
function stepFor(track, at, sound) {
  const action = track.kind === "ttl" ? "pulse" : track.kind === "led" ? "leds" : "play";
  const step = newStep(action, track.kind === "snd" ? [] : [track.n], at, sound);
  if (track.kind === "snd") step.params = { ...step.params, output: track.n };
  return step;
}

// "+ Step" / "+ Trial block": a menu of the protocol's lines, by module.
function AddMenu({ tracks, onStep, onBlock, compact = false }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const away = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", away);
    return () => document.removeEventListener("mousedown", away);
  }, [open]);
  const groups = [["ttl", "TTL lines"], ["led", "LED strips"], ["snd", "Sound outputs"]]
    .map(([k, title]) => [title, tracks.filter((t) => t.kind === k)]).filter(([, l]) => l.length);
  return (
    <div className={`pe-flow-add${compact ? " pe-flow-add--compact" : ""}`} ref={ref}>
      <button type="button" className="pe-flow-add-btn" disabled={!tracks.length}
        title={tracks.length ? "Add a step on one of the protocol's lines" : "Pick the hardware first (Hardware, above)"}
        onClick={() => setOpen(!open)}>+ Step</button>
      {onBlock && (
        <button type="button" className="pe-flow-add-btn" disabled={!tracks.length}
          title="Trials repeated with regular or random gaps; the steps inside are timed from each trial's start"
          onClick={onBlock}>+ Trial block</button>
      )}
      {open && (
        <div className="pe-flow-menu" role="menu">
          {groups.map(([title, list]) => (
            <div key={title} className="pe-flow-menu-group">
              <div className="pe-flow-menu-title">{title}</div>
              {list.map((t) => (
                <button key={t.key} type="button" role="menuitem" className={`pe-flow-menu-item pe-kind--${t.kind}`}
                  onClick={() => { setOpen(false); onStep(t); }}>
                  <span className="pe-flow-dot" />{t.label}<span className="pe-flow-menu-sub">{t.sub}</span>
                </button>
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// One step as a card: collapsed, a line of words; picked, its editor.
function FlowStep({ step, track, num, sound, inBlock, open, onPick, onChange, onRemove, cardRef }) {
  const kind = track?.kind ?? "other";
  const color = LED_ACTIONS.includes(step?.action) && /^#[0-9a-f]{6}$/i.test(step?.params?.color ?? "") ? step.params.color : null;
  return (
    <div ref={cardRef} className={`pe-flow-step pe-kind--${kind}${open ? " pe-flow-step--open" : ""}`}>
      <button type="button" className="pe-flow-step-head" onClick={onPick} aria-expanded={open}>
        <span className="pe-flow-time">{inBlock ? "+" : ""}{fmtS(step?.at_s ?? 0)}</span>
        <span className="pe-flow-dot" />
        <span className="pe-flow-line">{track ? track.label : "Several lines"}</span>
        {color && <span className="pe-flow-swatch" style={{ background: color }} />}
        <span className="pe-flow-what">{track ? stepSummary(step) : "edit it in the JSON view"}</span>
        <span className="pe-flow-chev" aria-hidden="true">{open ? "▾" : "▸"}</span>
      </button>
      {open && track && (
        <StepLine step={step} num={num} track={track} sound={sound} inBlock={inBlock}
          onChange={onChange} onRemove={onRemove} />
      )}
      {open && !track && (
        <div className="pe-flow-locked">
          This step drives several lines: change it in the JSON view.
          <button type="button" className="pe-remove" onClick={onRemove} title="Remove step">✕</button>
        </div>
      )}
    </div>
  );
}

// The protocol as a vertical flow, Scratch-style: steps in time order as
// cards, trial blocks as C-shaped blocks around their steps, "+ Step" /
// "+ Trial block" between them. picked (shared with the timeline) is the
// card that's open.
// blockTest: { index, el }: the Test button for the open trial block.
function ProtocolFlow({ steps, tracks, sound, picked, setPicked, update, blockNum, names, endS, declared, blockTest = null }) {
  const openRef = useRef(null);
  useEffect(() => {
    openRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [picked]);
  const trackOfStep = (s) => tracks.find((t) => t.key === trackOf(s)) ?? null;
  const numOf = (path) => Number(/step (\d+)$/.exec(names[path] ?? "")?.[1]) || 1;
  const order = (list) => list.map((s, i) => [s, i]).sort((a, b) => (Number(a[0]?.at_s) || 0) - (Number(b[0]?.at_s) || 0));
  const top = order(steps);
  const blockEnd = (b) => {
    const n = Math.max(1, Number(b.times) || 1);
    const span = "spread_s" in b ? Number(b.spread_s) || 0 : (n - 1) * ((Number(b.every_s) || 0) + (Number(b.jitter_s?.[1]) || 0));
    return (Number(b.at_s) || 0) + span;
  };
  const endOf = (s) => (s?.action === "repeat" ? blockEnd(s) : Number(s?.at_s) || 0);
  // Something new goes after *prev* (an item), before *next* if there's room.
  const atAfter = (prev, next) => {
    const a = prev ? endOf(prev) + 1 : 0.1;
    const b = next ? Number(next.at_s) || 0 : Infinity;
    return Math.round((a < b ? a : prev ? (endOf(prev) + b) / 2 : b / 2) * 1000) / 1000;
  };
  const setTop = (i, ns) => update({ steps: steps.map((x, j) => (j === i ? ns : x)) });
  const addTop = (item) => { update({ steps: [...steps, item] }); return steps.length; };
  const addStepAt = (track, at) => setPicked({ top: addTop(stepFor(track, at, sound)) });
  const addBlockAt = (at) => {
    const inner = tracks[0] ? [stepFor(tracks[0], 0, sound)] : [];
    setPicked({ wholeBlock: addTop({ at_s: at, action: "repeat", times: 5, every_s: 30, jitter_s: [0, 0], steps: inner }) });
  };
  const isOpen = (p) => !!picked && Object.keys(p).every((k) => picked[k] === p[k])
    && Object.keys(picked).length === Object.keys(p).length;
  const toggle = (p) => setPicked(isOpen(p) ? null : p);
  const gap = (prev, next, key) => (
    <div key={key} className="pe-flow-gap">
      <AddMenu compact tracks={tracks} onStep={(t) => addStepAt(t, atAfter(prev, next))}
        onBlock={() => addBlockAt(atAfter(prev, next))} />
    </div>
  );

  return (
    <div className="pe-flow">
      <div className="pe-flow-cap pe-flow-cap--start">▶ Recording starts · 0 s</div>
      {top.length === 0 && (
        <div className="pe-flow-empty">
          {tracks.length ? "No steps yet: add one, or a trial block." : "Pick the hardware this protocol drives first (Hardware, above)."}
        </div>
      )}
      {top.map(([s, i], k) => {
        const prev = k > 0 ? top[k - 1][0] : null;
        const items = [];
        if (k > 0) items.push(gap(prev, s, `g${i}`));
        if (s?.action === "repeat") {
          const p = { wholeBlock: i };
          const inner = order(s.steps ?? []);
          const n = blockNum[i];
          const spacing = "spread_s" in s
            ? `${s.times} trials at random within ${fmtS(s.spread_s)}`
            : `${s.times} trials every ${fmtS(s.every_s)}${Number(s.jitter_s?.[1]) > 0 ? ` (+${s.jitter_s[0] ?? 0}–${s.jitter_s[1]} s)` : ""}`;
          items.push(
            <div key={`b${i}`} className={`pe-flow-block${isOpen(p) ? " pe-flow-block--open" : ""}`}
              ref={isOpen(p) ? openRef : undefined}>
              <div className="pe-flow-block-head">
                <button type="button" className="pe-flow-block-title" onClick={() => toggle(p)} aria-expanded={isOpen(p)}>
                  <span className="pe-flow-time">{fmtS(s.at_s)}</span>
                  <b>Trial block {n}</b>
                  <span className="pe-flow-what">{spacing}</span>
                  <span className="pe-flow-chev" aria-hidden="true">{isOpen(p) ? "▾" : "▸"}</span>
                </button>
                {blockTest?.index === i && blockTest.el}
                <button type="button" className="pe-remove" title="Remove the trial block"
                  onClick={() => { update({ steps: steps.filter((_, j) => j !== i) }); setPicked(null); }}>✕</button>
              </div>
              {isOpen(p) && <BlockFields step={s} onChange={(ns) => setTop(i, ns)} />}
              <div className="pe-flow-block-body">
                {inner.length === 0 && <div className="pe-flow-empty">No steps in this block yet.</div>}
                {inner.map(([st, j]) => {
                  const ip = { block: i, inner: j };
                  const setInner = (fn) => setTop(i, { ...s, steps: fn(s.steps ?? []) });
                  return (
                    <FlowStep key={j} step={st} track={trackOfStep(st)} num={numOf(`${i}.*.${j}`)} sound={sound} inBlock
                      open={isOpen(ip)} onPick={() => toggle(ip)} cardRef={isOpen(ip) ? openRef : undefined}
                      onChange={(ns) => setInner((l) => l.map((y, m) => (m === j ? ns : y)))}
                      onRemove={() => { setInner((l) => l.filter((_, m) => m !== j)); setPicked(null); }} />
                  );
                })}
                <AddMenu compact tracks={tracks} onStep={(t) => {
                  const list = s.steps ?? [];
                  const at = list.length ? Math.max(...list.map((x) => Number(x.at_s) || 0)) + 1 : 0;
                  setTop(i, { ...s, steps: [...list, stepFor(t, at, sound)] });
                  setPicked({ block: i, inner: list.length });
                }} />
              </div>
              <div className="pe-flow-block-foot">each trial · block ends about {fmtS(blockEnd(s))}</div>
            </div>,
          );
        } else {
          const p = { top: i };
          items.push(
            <FlowStep key={`s${i}`} step={s} track={trackOfStep(s)} num={numOf(String(i))} sound={sound}
              open={isOpen(p)} onPick={() => toggle(p)} cardRef={isOpen(p) ? openRef : undefined}
              onChange={(ns) => setTop(i, ns)}
              onRemove={() => { update({ steps: steps.filter((_, j) => j !== i) }); setPicked(null); }} />,
          );
        }
        return items;
      })}
      <div className="pe-flow-gap pe-flow-gap--end">
        <AddMenu tracks={tracks} onStep={(t) => addStepAt(t, atAfter(top.at(-1)?.[0] ?? null, null))}
          onBlock={() => addBlockAt(atAfter(top.at(-1)?.[0] ?? null, null))} />
      </div>
      <div className="pe-flow-cap pe-flow-cap--end">
        ■ {declared ? `Ends at ${fmtTime(declared)}` : endS > 0 ? `Last step ends at ${fmtTime(endS, endS < 60)}` : "End"}
      </div>
    </div>
  );
}

// Which lines and sound outputs the protocol uses: TTL lines from those set
// to Scheduled on the TTL module (Settings), sound outputs from the sound
// module. A line with steps stays on; one used but not Scheduled is flagged.
// "2 TTL lines · 1 LED strip · 1 sound output", or a prompt when none.
function hwSummary(outputs) {
  const n = (k) => (outputs?.[k] ?? []).length;
  const part = (c, one) => (c ? `${c} ${one}${c === 1 ? "" : "s"}` : null);
  const parts = [part(n("ttl"), "TTL line"), part(n("leds"), "LED strip"), part(n("sound"), "sound output")].filter(Boolean);
  return parts.length ? parts.join(" · ") : "Pick what it drives";
}

// The protocol's hardware: which TTL lines, LED strips and sound outputs it
// drives (OutputPicker as children), with what the rig is missing; extra:
// the page's rig picker (which TTL module it's checked against).
function HardwareModal({ onClose, extra, unmet, tracks, children }) {
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); onClose(); } };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onClose]);
  return (
    <div className="modal-overlay pe-hw-overlay" onClick={onClose}>
      <div className="modal pe-hw-modal" role="dialog" aria-modal="true" aria-label="Protocol hardware"
        onClick={(e) => e.stopPropagation()}>
        <div className="pe-hw-head">
          <h3>Hardware</h3>
          <button type="button" className="pe-remove" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <p className="pe-hw-intro">
          Pick what this protocol drives; each becomes a row on the timeline. TTL lines are the TTL
          module&apos;s Protocol outputs (TTL card, Pins tab); LED strips come from its LED strips tab.
        </p>
        {extra && <div className="pe-hw-extra">{extra}</div>}
        {children}
        {unmet.length > 0 && (
          <div className="pe-hw-unmet">
            <b>Not ready on this rig</b>
            <ul>
              {unmet.map(([k, why]) => <li key={k}>{tracks.find((t) => t.key === k)?.label ?? k}: {why}</li>)}
            </ul>
          </div>
        )}
        <div className="pe-hw-foot">
          <button type="button" className="pe-small pe-hw-done" onClick={onClose}>Done</button>
        </div>
      </div>
    </div>
  );
}

function OutputPicker({ outputs, used, scheduled, pinConfigs, soundOutputs, hasTtl, hasSound, ledStrips, onChange,
  ttlLabel = null, soundModules = [] }) {
  const ttlChoices = [...new Set([...scheduled, ...outputs.ttl])].sort((a, b) => a - b);
  const sndChoices = Array.from({ length: Math.max(soundOutputs, ...outputs.sound, 0) }, (_, i) => i + 1);
  const ledChoices = [...new Set([...Object.keys(ledStrips ?? {}), ...(outputs.leds ?? [])])].sort();
  const toggle = (kind, n) => {
    const list = outputs[kind] ?? [];
    const next = list.includes(n) ? list.filter((x) => x !== n)
      : kind === "leds" ? [...list, n].sort() : [...list, n].sort((a, b) => a - b);
    onChange({ ...outputs, [kind]: next });
  };
  const chip = (kind, n, text, sub, bad) => {
    const on = (outputs[kind] ?? []).includes(n);
    const locked = on && (used[kind] ?? []).includes(n);
    return (
      <button key={`${kind}${n}`} type="button" aria-pressed={on} disabled={locked}
        className={`pe-pin${on ? " pe-pin--on" : ""}${bad ? " pe-pin--bad" : ""}`}
        title={locked ? "Has steps: remove them to drop this output" : bad ?? (on ? "Drop this output" : "Use this output")}
        onClick={() => toggle(kind, n)}>
        {text}{sub && <span className="pe-pin-gpio">{sub}</span>}
      </button>
    );
  };
  const count = (kind) => (outputs[kind] ?? []).length;
  const soundNames = soundModules.map((m) => m.name || m.id);
  return (
    <div className="pe-outputs">
      {/* The TTL module: its Protocol output lines and its LED strips. */}
      <section className={`pe-hw-mod${hasTtl ? "" : " pe-hw-mod--missing"}`}>
        <header className="pe-hw-mod-head">
          <span className="pe-hw-mod-type">TTL module</span>
          <span className="pe-hw-mod-name">{hasTtl ? (ttlLabel ?? "connected") : "none connected"}</span>
          <span className="pe-hw-mod-count">{count("ttl") + count("leds") ? `${count("ttl") + count("leds")} in use` : ""}</span>
        </header>
        <div className="pe-out-row">
          <span className="pe-out-kind" title="Pins whose Use is Protocol output (TTL card, Pins tab)">TTL lines</span>
          <div className="pe-pins">
            {ttlChoices.map((p) => {
              const label = pinLabel(pinConfigs, p);
              const bad = !scheduled.includes(p) ? `GPIO ${p} isn't a Protocol output on the TTL module` : null;
              return chip("ttl", p, label ?? `GPIO ${p}`, label ? String(p) : null, bad);
            })}
            {ttlChoices.length === 0 && (
              <span className="pe-out-none">
                {hasTtl ? "None: set a pin's Use to Protocol output on the TTL card." : "No TTL module connected."}
              </span>
            )}
          </div>
        </div>
        {(ledChoices.length > 0 || hasTtl) && (
          <div className="pe-out-row">
            <span className="pe-out-kind" title="Addressable LED strips (TTL card, LED strips tab)">LED strips</span>
            <div className="pe-pins">
              {ledChoices.map((n) => {
                const st = ledStrips?.[n];
                const bad = !st ? "No such LED strip on the TTL module"
                  : st.open === false ? (st.error || "The TTL module couldn't open this strip") : null;
                return chip("leds", n, st?.label || n, Number.isInteger(st?.count) ? `${st.count} LEDs` : null, bad);
              })}
              {ledChoices.length === 0 && (
                <span className="pe-out-none">None: add one on the TTL card&apos;s LED strips tab.</span>
              )}
            </div>
          </div>
        )}
      </section>

      {/* Sound: output numbers, played on every sound module. */}
      <section className={`pe-hw-mod${hasSound ? "" : " pe-hw-mod--missing"}`}>
        <header className="pe-hw-mod-head">
          <span className="pe-hw-mod-type">Sound module{soundNames.length > 1 ? "s" : ""}</span>
          <span className="pe-hw-mod-name" title={soundNames.length > 1 ? "Each one plays these outputs" : undefined}>
            {soundNames.length ? soundNames.join(", ") : "none connected"}
          </span>
          <span className="pe-hw-mod-count">{count("sound") ? `${count("sound")} in use` : ""}</span>
        </header>
        <div className="pe-out-row">
          <span className="pe-out-kind" title="Each output is a stereo pair of the card's channels">Outputs</span>
          <div className="pe-pins">
            {sndChoices.map((o) => chip("sound", o, `Output ${o}`, `ch ${chans(o)}`,
              o > soundOutputs ? "The sound module doesn't have this output" : null))}
            {sndChoices.length === 0 && (
              <span className="pe-out-none">{hasSound ? "The sound module reports no outputs." : "No sound module connected."}</span>
            )}
          </div>
        </div>
      </section>
    </div>
  );
}

// The timeline always covers at least the first 10 min and has room for 8
// rows (TTL lines, sound outputs), steps or not.
const TIMELINE_MIN_S = 600;

// renderTest(result, protocol): the Test routine controls; cursorT: seconds
// into a running test, drawn on the timeline. allowClear: show "Clear".
// scheduledPins: the TTL module's lines in Scheduled mode, the ones a
// protocol can use; pinConfigs: its pin settings (labels, other modes).
// ledStrips: the TTL module's LED strips ({ name: { count, label, open,
// error } }, protocolModules.ledStripsOf).
export default function ProtocolEditor({ protocol, onChange, scheduledPins, pinConfigs, moduleId,
  soundModules = [], renderTest, cursorT = null, allowClear = true, intro, ledStrips = null, hardwareExtra = null,
  ttlLabel = null }) {
  const [jsonMode, setJsonMode] = useState(false);
  const [jsonText, setJsonText] = useState("");
  const [jsonError, setJsonError] = useState(null);
  // What's picked on the timeline: a step { top: i }, a step in a trial
  // block { block: b, inner: j }, or a whole block { wholeBlock: b }.
  const [picked, setPicked] = useState(null);
  const [hwOpen, setHwOpen] = useState(false);
  const [allProblems, setAllProblems] = useState(false);
  const scheduled = useMemo(() => (scheduledPins ?? []).map(Number), [scheduledPins]);
  const norm = useMemo(() => normaliseProtocol(protocol ?? EMPTY_PROTOCOL), [protocol]);
  const outputs = norm.outputs;
  const steps = norm.steps;
  const used = useMemo(() => usedOutputs(steps), [steps]);
  // Checked as a design (any pin); whether the rig has the lines Scheduled
  // is a requirement, flagged on the line.
  // LED strips likewise: a strip the module lacks is flagged on its line, not
  // an error; the LED counts of the ones it has are checked.
  const stripCheck = useMemo(() => Object.fromEntries([
    ...(outputs.leds ?? []).map((n) => [n, { count: null, label: "", open: null }]),
    ...Object.entries(ledStrips ?? {}).map(([n, st]) => [n, { ...st, open: null }]),
  ]), [outputs.leds, ledStrips]);
  const { result, rows: stepRows, spans: stepSpans, bands: rawBands } = useProtocolExpansion(
    protocol ? norm : null, null, pinConfigs, moduleId, soundModules, outputs.ttl, stripCheck, outputs.leds ?? []);
  const sound = { modules: soundModules };
  const soundOutputs = Math.max(0, ...soundModules.map((m) => Number(m.outputs) || 0));
  const tracks = useMemo(() => tracksFor(outputs, pinConfigs, ledStrips), [outputs, pinConfigs, ledStrips]);
  const names = useMemo(() => stepNames(steps, tracks), [steps, tracks]);
  const flags = Object.fromEntries([
    ...outputs.ttl.filter((p) => !scheduled.includes(p)).map((p) => [`ttl:${p}`,
      moduleId ? "not a Protocol output on the TTL module" : "no TTL module connected"]),
    ...outputs.sound.filter((o) => o > soundOutputs).map((o) => [`snd:${o}`,
      soundModules.length ? "the sound module has no such output" : "no sound module connected"]),
    ...(outputs.leds ?? []).filter((n) => !ledStrips?.[n] || ledStrips[n].open === false).map((n) => [`led:${n}`,
      !moduleId ? "no TTL module connected"
        : !ledStrips?.[n] ? "no such LED strip on the TTL module"
          : "the TTL module couldn't open it"]),
  ]);

  const update = (patch) => onChange({ ...norm, ...patch });

  // Timeline: the protocol's lines (with steps or not), then the TTL
  // module's lines in other modes, greyed, for reference.
  const ref = useMemo(() => referenceLines(pinConfigs), [pinConfigs]);
  const rows = useMemo(() => {
    const out = [...stepRows];
    for (const o of outputs.sound) {
      if (!out.some((r) => r.key === `snd:${o}`)) out.push({ key: `snd:${o}`, label: `Sound ${o}`, sublabel: `ch ${chans(o)}` });
    }
    return [...out, ...ref.rows];
  }, [stepRows, outputs.sound, ref.rows]);
  const isPicked = (path) => {
    if (!picked || path === undefined) return false;
    if (picked.top !== undefined) return path === String(picked.top);
    const m = /^(\d+)\.\d+\.(\d+)$/.exec(path);
    return !!m && Number(m[1]) === picked.block && Number(m[2]) === picked.inner;
  };
  const spans = useMemo(() => [
    ...stepSpans.map((s) => ({ ...s, label: renameSteps(s.label, names), selected: isPicked(s.step) })),
    ...ref.spans,
    // isPicked reads `picked`, listed instead of the closure.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  ], [stepSpans, names, ref.spans, picked]);
  // Trial marks above the rows: blocks numbered as the table numbers them.
  const blockNum = useMemo(() => {
    const out = {};
    let n = 0;
    steps.forEach((s, i) => { if (s?.action === "repeat") out[i] = ++n; });
    return out;
  }, [steps]);
  const bands = useMemo(() => (rawBands ?? []).map((b) => ({
    ...b,
    group: (blockNum[b.block] ?? 1) - 1,
    label: String(b.trial + 1),
    title: `Trial block ${blockNum[b.block] ?? "?"} · trial ${b.trial + 1} · ${fmtTime(b.start, true)} → ${fmtTime(b.end, true)}`,
  })), [rawBands, blockNum]);

  // Timeline editing: a click or drag on a line adds a step there (a pulse
  // on a TTL line, a sound on a sound output; a drag sets its length), and
  // clicking a step opens it below the timeline.
  const createAt = (rowKey, start, end, mods = {}) => {
    // Inside a trial (unless Shift is held): the step goes into that trial
    // block, timed from the trial's start, so every trial gets it.
    const band = mods.shift ? null
      : (rawBands ?? []).find((b) => start >= b.start - 1e-9 && start <= b.end + 1e-9);
    let at = Math.round(start * 1000) / 1000;
    if (band) {
      const inner = steps[band.block]?.steps ?? [];
      const first = inner.length ? Math.min(...inner.map((x) => Number(x.at_s) || 0)) : 0;
      at = Math.max(0, Math.round((start - (band.start - first)) * 1000) / 1000);
    }
    const len = end === null ? null : Math.round((end - start) * 1000) / 1000;
    let step;
    if (typeof rowKey === "number") {
      step = newStep("pulse", [rowKey], at, sound);
      if (len) step.params = { ...step.params, width_s: len };
    } else if (String(rowKey).startsWith("snd:")) {
      step = newStep("play", [], at, sound);
      step.params = { ...step.params, output: Number(String(rowKey).slice(4)) };
      if (len) step.params.duration_s = len;
    } else if (String(rowKey).startsWith("led:")) {
      step = newStep("leds", [String(rowKey).slice(4)], at, sound);
      if (len) step.params.duration_s = len;
    } else return;
    if (band) {
      const inner = steps[band.block].steps ?? [];
      update({ steps: steps.map((x, j) => (j === band.block ? { ...x, steps: [...inner, step] } : x)) });
      setPicked({ block: band.block, inner: inner.length });
      return;
    }
    update({ steps: [...steps, step] });
    setPicked({ top: steps.length });
  };
  const pickBand = (band) => setPicked({ wholeBlock: band.block });
  // Test block: the picked trial block (or the block of a picked step) on its
  // own, moved to 0 s, so a block late in the routine can be tried now.
  const testIdx = picked?.wholeBlock ?? picked?.block;
  const testBlock = testIdx !== undefined && steps[testIdx]?.action === "repeat" ? steps[testIdx] : null;
  const blockProtocol = useMemo(() => (testBlock ? { ...norm, steps: [{ ...testBlock, at_s: 0 }] } : null),
    [norm, testBlock]);
  const { result: blockResult } = useProtocolExpansion(blockProtocol, null, pinConfigs, moduleId, soundModules,
    outputs.ttl, stripCheck, outputs.leds ?? []);
  const blockTestInfo = testBlock && blockResult ? {
    label: `trial block ${blockNum[testIdx]}`, at_s: Number(testBlock.at_s) || 0,
    protocol: blockProtocol, result: blockResult,
  } : null;
  const pickSpan = (span) => {
    const m = /^(\d+)(?:\.\d+\.(\d+))?$/.exec(String(span.step ?? ""));
    if (!m) return;
    setPicked(m[2] === undefined ? { top: Number(m[1]) } : { block: Number(m[1]), inner: Number(m[2]) });
  };
  const canCreate = (row) => typeof row.key === "number" || String(row.key).startsWith("snd:")
    || String(row.key).startsWith("led:");

  const declared = Number.isFinite(Number(norm.duration_s)) && Number(norm.duration_s) > 0
    ? Number(norm.duration_s) : null;

  const openJson = () => {
    setJsonText(JSON.stringify(norm, null, 2));
    setJsonError(null);
    setJsonMode(true);
  };
  const onJson = (text) => {
    setJsonText(text);
    try {
      const parsed = JSON.parse(text);
      setJsonError(null);
      onChange(parsed);
    } catch (e) {
      setJsonError(e.message);
    }
  };

  const errors = (result?.errors ?? []).map((m) => renameSteps(m, names));
  const warnings = (result?.warnings ?? []).map((m) => renameSteps(m, names));
  const unmet = Object.entries(flags);

  return (
    <div className="pe">
      {intro ?? null}

      <div className="pe-bar">
        <button type="button" className={`pe-hw-btn${unmet.length ? " pe-hw-btn--warn" : ""}`}
          onClick={() => setHwOpen(true)}
          title={unmet.length ? `This rig can't run it yet: ${unmet.map(([k, why]) => `${tracks.find((t) => t.key === k)?.label ?? k} (${why})`).join("; ")}`
            : "The TTL lines, LED strips and sound outputs this protocol drives"}>
          <span className="pe-hw-icon" aria-hidden="true">⚙</span>
          <span className="pe-hw-text">
            <span className="pe-hw-title">Hardware</span>
            <span className="pe-hw-sum">{hwSummary(outputs)}</span>
          </span>
          {unmet.length > 0 && <span className="pe-hw-flag" aria-label="Not ready">⚠</span>}
        </button>
        <NumField label="Duration" unit="s" value={norm.duration_s} width="6em"
          placeholder={result?.durationS > 0 ? `${Math.ceil(result.durationS)}` : "optional"}
          title="How long the protocol runs (optional). A timed session can take its length from it. Blank: until the last step ends."
          onChange={(v) => {
            if (v === "") {
              // eslint-disable-next-line no-unused-vars -- dropping the key
              const { duration_s, ...rest } = norm;
              onChange(rest);
            } else update({ duration_s: v });
          }} />
        {usesJitter(steps) && (
          <div className="pe-bar-random"
            title={norm.seed_mode === "per_session"
              ? "Trial blocks with jitter or random spacing place trials at random. Each session draws its own times when it's created; the timeline shows one example. The times used are saved with each session."
              : "Every session gets the same random schedule, the one shown. Change the pattern number for a different one. The times used are saved with each session."}>
            <label className="pe-field">
              <span className="pe-field-label">Random times</span>
              <select value={norm.seed_mode === "per_session" ? "per_session" : "fixed"}
                onChange={(e) => update({ seed_mode: e.target.value })}>
                <option value="per_session">New each session</option>
                <option value="fixed">Same every session</option>
              </select>
            </label>
            {norm.seed_mode !== "per_session" && (
              <NumField label="Pattern" int min={0} value={norm.seed ?? 1} width="6em"
                onChange={(v) => update({ seed: v })} />
            )}
            <button type="button" className="pe-small" title={norm.seed_mode === "per_session" ? "Show another example" : "New pattern"}
              onClick={() => update({ seed: Math.floor(Math.random() * 1e6) })}>
              ⟳
            </button>
          </div>
        )}
        <span className="pe-bar-help" tabIndex={0}
          title="Steps run on the modules during every recording, timed from session start on their PTP clocks. A TTL line must be a Protocol output (TTL card, Pins tab) to be used; manual pulses on it are refused while recording. Click the timeline to add a step, drag to pan.">
          ⓘ How it runs
        </span>
        {renderTest && renderTest(result, norm, null, "bar")}
      </div>

      {hwOpen && (
        <HardwareModal onClose={() => setHwOpen(false)} extra={hardwareExtra} unmet={unmet} tracks={tracks}>
          <OutputPicker outputs={outputs} used={used} scheduled={scheduled} pinConfigs={pinConfigs}
            soundOutputs={soundOutputs} hasTtl={!!moduleId} hasSound={soundModules.length > 0}
            ledStrips={ledStrips} onChange={(o) => update({ outputs: o })}
            ttlLabel={ttlLabel} soundModules={soundModules} />
        </HardwareModal>
      )}

      <div className={`pe-timeline${result && !result.ok ? " pe-timeline--invalid" : ""}`}>
        <ProtocolTimeline
          rows={rows}
          spans={spans}
          bands={bands}
          duration={Math.max(result?.durationS ?? 0, declared ?? 0)}
          endT={declared}
          minDuration={TIMELINE_MIN_S}
          alwaysShow
          minRows={8}
          cursorT={cursorT}
          onCreate={createAt}
          onPick={pickSpan}
          onPickBand={pickBand}
          canCreate={canCreate}
          emptyText="Open Hardware (above) and pick the TTL lines, LED strips and sound outputs this protocol uses."
        />
      </div>
      {result && (
        <div className="pe-check">
          <div className={`pe-summary${result.ok ? "" : " pe-summary--bad"}`}>
            <span className="pe-summary-icon" aria-hidden="true">{result.ok ? "✓" : "✕"}</span>
            {result.ok
              ? `Valid: ${[
                result.edges.length || (!result.cues.length && !result.leds.length)
                  ? `${result.edges.length} edges on ${result.pins.length ? result.pins.map((p) => pinName(pinConfigs, p)).join(", ") : "no lines"}` : null,
                result.cues.length
                  ? `${result.cues.length} sound${result.cues.length === 1 ? "" : "s"} on output ${result.outputs.join(", ")}` : null,
                result.leds.length
                  ? `${result.leds.length} LED change${result.leds.length === 1 ? "" : "s"} on ${result.strips.map((n) => ledStrips?.[n]?.label || n).join(", ")}` : null,
              ].filter(Boolean).join(", ")}, last at ${fmtTime(result.durationS, result.durationS < 60)}`
              : `${errors.length} problem${errors.length === 1 ? "" : "s"}: the modules will refuse to record with this protocol`}
          </div>
          {unmet.length > 0 && (
            <div className="pe-msg pe-msg--warn">
              ⚠ This rig can&apos;t run it yet:{" "}
              <button type="button" className="pe-link" onClick={() => setHwOpen(true)}>see Hardware</button>
            </div>
          )}
          {errors.slice(0, allProblems ? 50 : 3).map((m, i) => <div key={`e${i}`} className="pe-msg pe-msg--error">{m}</div>)}
          {warnings.slice(0, allProblems ? 20 : Math.max(0, 3 - errors.length)).map((m, i) => <div key={`w${i}`} className="pe-msg pe-msg--warn">⚠ {m}</div>)}
          {errors.length + warnings.length > 3 && (
            <button type="button" className="pe-link pe-msg" onClick={() => setAllProblems(!allProblems)}>
              {allProblems ? "Show fewer" : `Show all ${errors.length + warnings.length} messages`}
            </button>
          )}
          {result.ok && result.edges.length > 0 && result.edges[0].t_s < 0.05 && (
            <div className="pe-msg pe-msg--warn">
              ⚠ The first TTL step at {result.edges[0].t_s} s lands a few ms late (the protocol starts with the
              recording); use 0.05 s or later where exact timing matters.
            </div>
          )}
        </div>
      )}


      <section className="pe-flow-wrap">
        <div className="pe-flow-title">
          <span>Steps</span>
          <span className="pe-flow-title-hint">in time order; click one to edit it, or click the timeline</span>
          <span className="pe-flow-tools">
            <button type="button" className="pe-small"
              onClick={() => { if (jsonMode) setJsonMode(false); else openJson(); }}>
              {jsonMode ? "Back to steps" : "Edit as JSON"}
            </button>
            {protocol && allowClear && (
              <button type="button" className="pe-small pe-danger" onClick={() => onChange(null)}>
                Clear protocol
              </button>
            )}
          </span>
        </div>
        {jsonMode ? (
          <div className="pe-json">
            <textarea value={jsonText} spellCheck={false} rows={14} onChange={(e) => onJson(e.target.value)} />
            {jsonError && <div className="pe-msg pe-msg--error">JSON: {jsonError}</div>}
          </div>
        ) : (
          <ProtocolFlow steps={steps} tracks={tracks} sound={sound} picked={picked} setPicked={setPicked}
            update={update} blockNum={blockNum} names={names} endS={result?.durationS ?? 0} declared={declared}
            blockTest={renderTest && blockTestInfo ? { index: testIdx, el: renderTest(result, norm, blockTestInfo, "block") } : null} />
        )}
      </section>
    </div>
  );
}
