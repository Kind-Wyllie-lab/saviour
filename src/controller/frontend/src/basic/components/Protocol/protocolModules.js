// What the protocol designer and the New Session form need to know about the
// modules a protocol can run on: TTL modules' Scheduled pins, sound modules'
// files and outputs (the `sound_hardware` section a sound module reports),
// and the session check, the twin of protocol_library.check_for_session.

import { expand, fmtTime, moduleTags } from "../../utils/sessionProtocol";

const isType = (m, kind) => String(m?.type ?? "").includes(kind);

export function scheduledPins(module) {
  return Object.entries(module?.config?.ttl?.pins ?? {})
    .filter(([, c]) => c?.mode === "scheduled")
    .map(([p]) => Number(p))
    .sort((a, b) => a - b);
}

/** A TTL module's LED strips: { name: { count, label, driver, bus,
 *  data_gpio, rgbw, open, error } }. From the `led_strip_status` section the
 *  module reports: open strips (open: true) and configured ones it couldn't
 *  open (open: false, error: why); a module that hasn't reported one is
 *  taken at its `ttl.led_strips` settings (open: null). */
export function ledStripsOf(module) {
  const cfg = module?.config ?? {};
  const settings = cfg.ttl?.led_strips && typeof cfg.ttl.led_strips === "object" ? cfg.ttl.led_strips : {};
  const status = cfg.led_strip_status;
  const out = {};
  // A reported strip says rgbw; settings say it as rgbw (PIO) or an RGBW
  // colour order (SPI).
  const base = (n, s) => {
    const driver = s?.driver || "spi";
    return { count: Number.isInteger(s?.count) ? s.count : null, label: s?.label || "", driver,
      bus: s?.bus ?? null, data_gpio: s?.data_gpio ?? (driver === "pio" ? s?.gpio ?? null : null),
      rgbw: typeof s?.rgbw === "boolean" ? s.rgbw : String(s?.order ?? "").endsWith("W") };
  };
  if (status && status.strips && typeof status.strips === "object") {
    for (const [n, s] of Object.entries(status.strips)) out[n] = { ...base(n, s), open: true };
    for (const [n, why] of Object.entries(status.errors ?? {})) {
      out[n] = { ...base(n, settings[n]), open: false, error: why };
    }
  } else {
    for (const [n, s] of Object.entries(settings)) out[n] = { ...base(n, s), open: null };
  }
  return out;
}

/** name -> LED count for expand(): the strips a protocol may drive (every
 *  one not known to be broken). */
export function ledCounts(strips) {
  return Object.fromEntries(Object.entries(strips ?? {}).filter(([, s]) => s.open !== false)
    .map(([n, s]) => [n, s.count]));
}

/** A sound module's reported files ({name: length_s|null}) and output count;
 *  null for what it hasn't reported. */
export function soundHardware(module) {
  const hw = module?.config?.sound_hardware ?? {};
  const files = hw.files && typeof hw.files === "object" && !Array.isArray(hw.files) ? hw.files : null;
  const outputs = Number.isInteger(hw.outputs) && hw.outputs >= 1 ? hw.outputs : null;
  // Built sounds the module renders at any length (up to recipeMax s).
  const recipes = Array.isArray(hw.recipes) ? hw.recipes : [];
  const recipeMax = Number(hw.recipe_max_s) || 300;
  return { files, outputs, board: hw.board ?? null, recipes, recipeMax };
}

/** Sound modules in a module list (array or {id: module}), for the designer:
 *  [{ id, name, files, outputs, board }]. */
export function soundModulesOf(modules) {
  const list = Array.isArray(modules) ? modules : Object.values(modules ?? {});
  return list.filter((m) => isType(m, "sound"))
    .map((m) => ({ id: m.id, name: m.name || m.id, ...soundHardware(m) }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

/** Will the protocol run on these modules? { errors, warnings, runs, durationS }. */
export function checkForSession(protocol, targetModules, durationMinutes) {
  if (!protocol) return { errors: [], warnings: [], runs: [] };
  const base = expand(protocol);
  if (!base.ok) return { errors: base.errors.slice(0, 3).map((e) => `Protocol: ${e}`), warnings: [], runs: [] };
  const ids = new Set(targetModules.map((m) => m.id));
  const errors = [...moduleTags(protocol)].filter((t) => !ids.has(t)).sort()
    .map((t) => `A step is for module ${t}, which isn't in this target.`);
  const ttl = targetModules.filter((m) => isType(m, "ttl"));
  const sound = targetModules.filter((m) => isType(m, "sound"));
  if (base.edges.length && !ttl.length) errors.push("The protocol drives TTL pins, but no TTL module is in this target.");
  if (base.cues.length && !sound.length) errors.push("The protocol plays sounds, but no sound module is in this target.");
  if (base.leds.length && !ttl.length) errors.push("The protocol drives LED strips, but no TTL module is in this target.");
  if (errors.length) return { errors, warnings: [], runs: [] };
  const runs = [];
  const warnings = [];
  for (const m of base.edges.length || base.leds.length ? ttl : []) {
    const strips = ledStripsOf(m);
    const exp = expand(protocol, { moduleId: m.id, moduleType: "ttl", allowedPins: scheduledPins(m),
      ledStrips: ledCounts(strips) });
    if (!exp.ok) {
      errors.push(...exp.errors.slice(0, 3).map((e) => `${m.name || m.id}: ${e}`));
      for (const [n, s] of Object.entries(strips)) {
        if (s.error && exp.errors.some((e) => e.includes(`"${n}"`))) errors.push(`${m.name || m.id}: ${s.error}`);
      }
    } else runs.push({ module: m, kind: "ttl", edges: exp.edges.length, pins: exp.pins, strips: exp.strips });
  }
  for (const m of base.cues.length ? sound : []) {
    const { files, outputs } = soundHardware(m);
    const exp = expand(protocol, { moduleId: m.id, moduleType: "sound", soundFiles: files, outputs });
    if (!exp.ok) errors.push(...exp.errors.slice(0, 3).map((e) => `${m.name || m.id}: ${e}`));
    else {
      runs.push({ module: m, kind: "sound", cues: exp.cues.length, outputs: exp.outputs });
      if (files === null || outputs === null) {
        warnings.push(`${m.name || m.id} hasn't reported its sound files and outputs: they're checked when the recording starts.`);
      }
    }
  }
  if (durationMinutes && base.durationS > durationMinutes * 60) {
    warnings.push(`The protocol runs ${fmtTime(base.durationS)}, longer than the session: its last steps won't run.`);
  }
  return { errors, warnings, runs, durationS: base.durationS };
}

/** Why a rig test can't start now, or null. result: the designer's
 *  expansion; ttl: the TTL module (or null); sounds: the sound modules (full
 *  module records); scheduled: the TTL module's Scheduled lines. */
export function rigTestBlocked({ result, ttl, sounds = [], loggedIn, scheduled = [] }) {
  const busy = (m) => m.status === "RECORDING";
  const off = (m) => m.online === false;
  const hasTtl = (result?.edges?.length ?? 0) > 0 || (result?.leds?.length ?? 0) > 0;
  const hasSound = (result?.cues?.length ?? 0) > 0;
  if (!loggedIn) return "Sign in as admin to run a test.";
  if (!result || (!hasTtl && !hasSound)) return "Add some steps first.";
  if (!result.ok) return "Fix the problems first.";
  if (hasTtl) {
    if (!ttl) return "No TTL module connected for the TTL steps.";
    if (busy(ttl)) return "Recording: the TTL module is busy.";
    if (off(ttl)) return "The TTL module is offline.";
    if (result.pins.some((p) => !scheduled.includes(p))) return "Set the lines it uses to Protocol output first (TTL card, Pins tab).";
    const strips = ledCounts(ledStripsOf(ttl));
    if ((result.strips ?? []).some((s) => !(s in strips))) return "Set up the LED strips it uses first (TTL card, LED strips tab).";
  }
  if (hasSound) {
    if (!sounds.length) return "No sound module connected for the sound steps.";
    if (sounds.some(busy)) return "Recording: the sound module is busy.";
    if (sounds.some(off)) return "The sound module is offline.";
  }
  return null;
}
