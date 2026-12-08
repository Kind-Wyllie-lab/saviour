import { useState } from "react";
import socket from "/src/socket";
import AddPinModal from "./AddPinModal";
import SyncGuideModal from "./SyncGuideModal";
import {
  ROLES, USES, SYNC_SYSTEMS, CONFIRM_MAX_AGE_DAYS, SYNC_APPLICATIONS,
  roleLabel, pinLabel, pinRole, pinSystem, applicationOf, channelLabel, systemName,
  validateTTL, DIGITAL_IN_CHANNELS, BNC,
} from "/src/basic/utils/ttlApplications";
import { formatUtc } from "/src/basic/utils/time";

// The TTL card's GPIO tab (plans/ttl-applications-ephys-sync.md). Each pin
// has a use: a sync line (pseudorandom pulses another system records), an
// experiment marker (active for the whole recording) or a protocol output
// (driven by the session protocol, offered in the Protocol designer under
// its label), plus less common uses under "More". A sync line can say which
// system it feeds (Open Ephys / Neurologger): that's what makes the module
// an "Ephys sync" module for rig checks and sessions, and brings the wiring
// guide and the "seen on the acquisition system" confirmations (kept on the
// controller, ttl_lines.py).

const MORE = Object.keys(ROLES).filter((r) => !USES.includes(r));
// Modes with a pattern of their own for "Play 5 s". A protocol output's
// pattern is the protocol (Protocol tab → Test routine), and a manual line
// has none: for those the module's test falls back to a 2 Hz square wave,
// which on a shocker or stimulator line is not what anyone wants.
const PATTERN_MODES = new Set([
  "pseudorandom", "experiment_clock", "interval_pulse", "experiment_marker", "experiment_start",
]);

// The BNC pins, SYNC first (GPIO 26, then 19 OPTION).
const BNC_PINS = Object.keys(BNC).sort((a, b) => (BNC[a].key === "sync" ? -1 : BNC[b].key === "sync" ? 1 : 0));

const LABEL_HINT = {
  protocol: "e.g. LED bar (the name in protocols)",
  sync: "optional, e.g. Sync to Open Ephys",
  experiment_marker: "optional, e.g. Recording on",
};

const STATE_TEXT = {
  confirmed: "Confirmed",
  stale: "Confirm again",
  changed: "Wiring changed",
  unconfirmed: "Not confirmed",
};

function defaultsFor(schema, mode) {
  return Object.fromEntries(
    Object.entries(schema[`_${mode}`] ?? {}).map(([k, v]) => [k.replace(/^_/, ""), v.default ?? ""]));
}

function formatWhen(epochS) {
  if (!epochS) return "";
  return formatUtc(epochS);
}

function ModeFields({ schema, mode, settings, onChange }) {
  return Object.entries(schema[`_${mode}`] ?? {}).map(([k, meta]) => {
    const field = k.replace(/^_/, "");
    return (
      <div key={k} className="field">
        <label title={meta.description}>{field.replace(/_/g, " ")}</label>
        <input
          type={meta.type === "float" || meta.type === "int" ? "number" : "text"}
          min={meta.min} max={meta.max}
          step={meta.type === "float" ? "any" : undefined}
          value={settings[field] ?? ""}
          onChange={(e) => {
            const raw = e.target.value;
            let val = raw;
            if (meta.type === "float") val = raw === "" ? "" : parseFloat(raw);
            else if (meta.type === "int") val = raw === "" ? "" : parseInt(raw, 10);
            onChange(field, Number.isNaN(val) ? raw : val);
          }}
        />
      </div>
    );
  });
}

export default function TTLLinesEditor({
  id, module, ttlCfg, schema, availablePins, setFormData, loggedIn,
  testPin, pinTestState, holdPin, heldPins = {}, status,
  moved = {}, setMoved = () => {}, view = "gpio",
}) {
  // view "sync" (External sync tab): the BNC pins, GPIO 26 SYNC (a sync
  // line, with its system, channel, guide and confirmations) and 19 OPTION
  // (any output use), each added or removed there and fixed to its pin, plus
  // an older sync line on another pin. view "gpio" (GPIO tab): every other
  // line; the BNC pins are greyed out in its pickers. A line's use can't
  // move it between tabs: the GPIO tab doesn't offer "Sync line".
  const syncView = view === "sync";
  const onBnc = (g) => String(g) in BNC;
  const app = applicationOf(ttlCfg);
  const activeLow = (ttlCfg.active_logic ?? "active_low") === "active_low";
  const isSync = SYNC_APPLICATIONS.includes(app);
  const [adding, setAdding] = useState(false);
  const allPins = Object.entries(ttlCfg.pins ?? {}).sort(([a], [b]) => Number(a) - Number(b));
  const inSyncTab = ([g, p]) => onBnc(g) || pinRole(p) === "sync";
  const pins = allPins.filter((e) => inSyncTab(e) === syncView);
  const syncElsewhere = syncView ? [] : allPins.filter(inSyncTab);
  // A sync line set up before the BNC pins were fixed, on another pin.
  const strayGpio = allPins.find(([g, p]) => pinRole(p) === "sync" && !onBnc(g))?.[0];
  // What already holds each pin: another line (its label or use) or an LED
  // strip's data pin. Those pins are shown greyed out with the reason
  // rather than silently left out of the pickers.
  const takenBy = {};
  for (const [g, p] of Object.entries(ttlCfg.pins ?? {})) {
    takenBy[g] = p.label || roleLabel(pinRole(p));
  }
  for (const strip of Object.values(ttlCfg.led_strips ?? {})) {
    if (strip?.gpio != null) {
      takenBy[String(strip.gpio)] = strip.label || "LED strip";
    }
  }
  const stripOn = { ...takenBy };  // before the BNC labels: who really holds it
  for (const g of BNC_PINS) takenBy[g] = BNC[g].label;
  const unassigned = availablePins.filter((p) => !(String(p) in takenBy));
  const problems = validateTTL(ttlCfg);
  const lineState = Object.fromEntries((status?.lines ?? []).map((l) => [String(l.gpio), l]));
  // Lines wired to the acquisition system: confirmations and the guide.
  const wired = isSync ? allPins.filter(([, p]) => ROLES[pinRole(p)]?.channel) : [];
  const anyUnconfirmed = wired.some(([g]) => lineState[g]?.state !== "confirmed");
  const [guideOpen, setGuideOpen] = useState(false);
  const savedTtl = module.config?.ttl ?? {};
  const savedPins = savedTtl.pins ?? {};

  const setPin = (gpio, next) => setFormData((prev) => ({
    ...prev, ttl: { ...prev.ttl, pins: { ...prev.ttl.pins, [gpio]: next } } }));

  const changeUse = (gpio, role) => {
    const pin = ttlCfg.pins[gpio];
    const mode = ROLES[role].modes[0];
    const base = mode === pin.mode ? pin : { mode, ...defaultsFor(schema, mode) };
    const { role: _legacy, channel: _c, system: _s, ...rest } = base;
    const next = { ...rest, mode, label: pin.label ?? "" };
    if (ROLES[role].channel && pin.channel) next.channel = pin.channel;
    if (role === "sync") next.system = pinSystem(pin, ttlCfg) ?? "";
    setPin(gpio, next);
  };
  const changeField = (gpio, field, val) =>
    setPin(gpio, { ...ttlCfg.pins[gpio], [field]: val });
  const removePin = (gpio) => setFormData((prev) => {
    const next = { ...prev.ttl.pins };
    delete next[gpio];
    return { ...prev, ttl: { ...prev.ttl, pins: next } };
  });
  // Move a configured line to another free pin, keeping its use and
  // settings. moved[new] = the GPIO it was saved on (state held by the card,
  // which offers to renumber protocols at Save).
  const movePin = (from, to) => {
    if (String(from) === String(to)) return;
    setFormData((prev) => {
      const next = { ...prev.ttl.pins, [to]: prev.ttl.pins[from] };
      delete next[from];
      return { ...prev, ttl: { ...prev.ttl, pins: next } };
    });
    setMoved((m) => {
      const origin = m[from] ?? from;
      const { [from]: _gone, ...rest } = m;
      return String(origin) === String(to) ? rest : { ...rest, [to]: origin };
    });
  };
  // Set up a BNC pin with its default use: a sync line feeding Open Ephys
  // on SYNC, a clock on OPTION.
  const addBnc = (gpio) => {
    const role = BNC[gpio].default_role;
    const mode = ROLES[role].modes[0];
    setPin(gpio, { mode, label: "", ...(role === "sync" ? { system: "open_ephys" } : {}),
      ...defaultsFor(schema, mode) });
  };
  // Why a BNC pin can't be added now, or null.
  const bncBlocked = (g) => {
    if (!availablePins.map(String).includes(g)) return "Not a free GPIO on this module";
    if (ttlCfg.pins?.[g]) return null;
    if (stripOn[g]) return `GPIO ${g} is used by ${stripOn[g]}`;
    if (BNC[g].key === "sync" && strayGpio != null) {
      return `The sync line is on GPIO ${strayGpio}: move it to GPIO ${g} below`;
    }
    return null;
  };
  const addLine = (gpio, role) => {
    const mode = ROLES[role].modes[0];
    setPin(gpio, { mode, label: "", ...(role === "sync" ? { system: "" } : {}),
      ...defaultsFor(schema, mode) });
  };

  // A confirmation is tied to the saved wiring; unsaved edits to the line
  // would make it describe something the module isn't doing.
  const unsaved = (gpio) => {
    const a = ttlCfg.pins[gpio] ?? {}, b = savedPins[gpio] ?? {};
    return a.mode !== b.mode || String(a.channel ?? "") !== String(b.channel ?? "")
      || pinSystem(a, ttlCfg) !== pinSystem(b, savedTtl);
  };
  const confirm = (gpio) => socket.emit("confirm_ttl_line", { module_id: id, gpio: Number(gpio) });
  const clear = (gpio) => socket.emit("clear_ttl_line", { module_id: id, gpio: Number(gpio) });

  const roleOptions = (gpio) => (BNC[gpio]
    ? BNC[gpio].roles.map((r) => <option key={r} value={r}>{roleLabel(r)}</option>)
    : (
      <>
        {USES.filter((r) => r !== "sync").map((r) => <option key={r} value={r}>{roleLabel(r)}</option>)}
        <optgroup label="More">
          {MORE.map((r) => <option key={r} value={r}>{roleLabel(r)}</option>)}
        </optgroup>
      </>
    ));

  const renderSlot = (g) => {
    const blocked = bncBlocked(g);
    const sync = BNC[g].key === "sync";
    return (
      <div key={g} className="pin-card ttl-bnc-empty">
        <div className="pin-card-title">
          <span className="ttl-line-name">{BNC[g].label}</span>
          <span className="ttl-bnc-pin">{pinLabel(g)}</span>
        </div>
        <p className="field-hint">
          {sync
            ? "Not set up. A sync line sends pseudorandom pulses that Open Ephys (or a neurologger) records, for lining its data up with this rig's."
            : "Not set up. Any output: a clock, a start pulse, an experiment marker, a protocol output…"}
        </p>
        <div>
          <button type="button" className="btn-test-pin" disabled={!!blocked}
            title={blocked ?? (sync ? "Adds a sync line feeding Open Ephys" : "Adds a clock (1 s, 75 %); change its use below")}
            onClick={() => addBnc(g)}>
            {sync ? "Add sync line" : "Add OPTION line"}
          </button>
          {blocked && <span className="field-hint"> {blocked}</span>}
        </div>
      </div>
    );
  };

  const renderCard = ([gpio, pin]) => {
    const roleKey = pinRole(pin);
    const role = ROLES[roleKey];
    const isOutput = role ? role.output : pin.mode !== "input";
    const system = pinSystem(pin, ttlCfg);
    const ls = lineState[gpio];
    const testing = pinTestState[gpio];
    const showChannel = role?.channel && (roleKey === "sync" ? !!system : isSync);
    const confirmable = isSync && showChannel;
    return (
      <div key={gpio} className={`pin-card pin-card--${isOutput ? "output" : "input"}`}>
        <div className="pin-card-title">
          <span className="ttl-line-name">{pin.label || roleLabel(roleKey)}</span>
          <button className="btn-remove" type="button" title="Remove this line"
            onClick={() => removePin(gpio)}>✕</button>
        </div>
        <div className="pin-card-controls">
          {onBnc(gpio) ? (
            <span className="ttl-bnc-pin" title="Wired to this BNC on the enclosure">
              {BNC[gpio].label} · {pinLabel(gpio)}
            </span>
          ) : syncView ? (
            <button type="button" className="btn-test-pin"
              disabled={!!ttlCfg.pins?.[BNC_PINS[0]] || !!stripOn[BNC_PINS[0]]}
              title={`The ${BNC[BNC_PINS[0]].label} is ${pinLabel(BNC_PINS[0])}`}
              onClick={() => movePin(gpio, BNC_PINS[0])}>
              {pinLabel(gpio)} · move to GPIO {BNC_PINS[0]}
            </button>
          ) : (
          <select className="pin-label-select" value={gpio}
            aria-label="Pin"
            title="Move this line to another free pin (keeps its use and settings)"
            disabled={!!heldPins[gpio] || testing === "testing"}
            onChange={(e) => movePin(gpio, e.target.value)}>
            {[...new Set([Number(gpio), ...availablePins.map(Number)])]
              .sort((a, b) => a - b).map((p) => {
                const other = String(p) !== String(gpio) && takenBy[String(p)];
                return (
                  <option key={p} value={p} disabled={!!other}>
                    {pinLabel(p)}{other ? ` · ${other}` : ""}
                  </option>
                );
              })}
          </select>
          )}
          {isOutput && holdPin && (
            <button type="button"
              className={`btn-test-pin${heldPins[gpio] ? " btn-test-pin--active" : ""}`}
              disabled={testing === "testing"}
              title={heldPins[gpio]
                ? "Turn the line off again"
                : `Hold the line on (its active level, ${activeLow ? "LOW: active-low wiring" : "HIGH"}) until pressed again, 60 s at most: a wiring check`}
              onClick={() => holdPin(gpio)}>
              {heldPins[gpio] ? "On · turn off" : "Turn on"}
            </button>
          )}
          {isOutput && PATTERN_MODES.has(pin.mode) && (
            <button type="button"
              className={`btn-test-pin${testing === "testing" ? " btn-test-pin--active" : testing === "done" ? " btn-test-pin--done" : ""}`}
              disabled={testing === "testing" || !!heldPins[gpio] || unsaved(gpio)}
              title={unsaved(gpio) ? "Save first" : "Send what this line sends in a recording (sync pulses, clock, marker…) for 5 seconds"}
              onClick={() => testPin(gpio)}>
              {testing === "testing" ? "Playing…" : testing === "done" ? "Done" : "Play 5 s"}
            </button>
          )}
        </div>

        {roleKey !== "sync" && (
          <div className="field">
            <label>Use</label>
            <select value={role && (!BNC[gpio] || BNC[gpio].roles.includes(roleKey)) ? roleKey : ""}
              onChange={(e) => changeUse(gpio, e.target.value)}>
              {(!role || (BNC[gpio] && !BNC[gpio].roles.includes(roleKey))) && (
                <option value="">{role ? `${roleLabel(roleKey)} (not allowed here)` : `${pin.mode} (unknown)`}</option>
              )}
              {roleOptions(gpio)}
            </select>
          </div>
        )}
        {role && <p className="field-hint ttl-use-hint">{role.description}</p>}
        {moved[gpio] != null && pin.mode === "scheduled" && (
          <p className="field-hint ttl-moved-hint">
            Moved from GPIO {moved[gpio]}. When you save, you&apos;ll be asked whether to
            move protocol steps on GPIO {moved[gpio]} to GPIO {gpio} too.
          </p>
        )}

        {roleKey === "sync" && (
          <div className="field">
            <label title="Optional. Naming the system adds its wiring guide and line checks, and lets sessions with External sync find this module.">
              Used with
            </label>
            <select value={system ?? ""} onChange={(e) => changeField(gpio, "system", e.target.value)}>
              <option value="">Not specified</option>
              {Object.entries(SYNC_SYSTEMS).map(([k, s]) => (
                <option key={k} value={k}>{s.label}</option>
              ))}
            </select>
          </div>
        )}
        {showChannel && (
          <div className="field">
            <label>{channelLabel(app)}</label>
            <select value={pin.channel ?? ""}
              onChange={(e) => changeField(gpio, "channel",
                e.target.value === "" ? "" : parseInt(e.target.value, 10))}>
              <option value="">Choose…</option>
              {/* keep a saved value outside 1-8 visible rather than dropping it */}
              {[...new Set([...DIGITAL_IN_CHANNELS,
                ...(pin.channel ? [Number(pin.channel)] : [])])].sort((a, b) => a - b)
                .map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
          </div>
        )}
        <div className="field">
          <label>Label</label>
          <input type="text" value={pin.label ?? ""}
            placeholder={LABEL_HINT[roleKey] ?? "optional"}
            onChange={(e) => changeField(gpio, "label", e.target.value)} />
        </div>
        {roleKey === "sync" ? (
          <details className="ttl-line-timing">
            <summary>Pulse timing</summary>
            <ModeFields schema={schema} mode={pin.mode} settings={pin}
              onChange={(f, v) => changeField(gpio, f, v)} />
          </details>
        ) : (
          <ModeFields schema={schema} mode={pin.mode} settings={pin}
            onChange={(f, v) => changeField(gpio, f, v)} />
        )}

        {confirmable && (
          <div className={`ttl-line-confirm ttl-line-confirm--${ls?.state ?? "unconfirmed"}`}>
            <span className="ttl-line-confirm__state">
              {STATE_TEXT[ls?.state] ?? STATE_TEXT.unconfirmed}
              {ls?.confirmed_at && ls.state !== "unconfirmed" && ` · ${formatWhen(ls.confirmed_at)}`}
            </span>
            <button type="button" className="copy-btn"
              disabled={!loggedIn || unsaved(gpio) || !pin.channel}
              title={!loggedIn ? "Sign in as admin"
                : unsaved(gpio) ? "Save first: the confirmation is for the saved wiring"
                : !pin.channel ? `Choose the ${channelLabel(app)} first`
                : `You saw this line's pulses in ${systemName(app)}`}
              onClick={() => confirm(gpio)}>
              Seen in {systemName(app)}
            </button>
            {ls?.confirmed_at && loggedIn && (
              <button type="button" className="copy-btn" onClick={() => clear(gpio)}>Clear</button>
            )}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="ttl-lines">
      {problems.length > 0 && (
        <ul className="ttl-lines__problems">
          {problems.map((p) => <li key={p}>{p}</li>)}
        </ul>
      )}
      {syncView && isSync && status?.last_verified && (
        <p className="ttl-lines__verified">
          ✓ Sync verified by the alignment of <strong>{status.last_verified.session}</strong>
          {status.last_verified.r2 != null && <> (R² {Number(status.last_verified.r2).toFixed(6)})</>}
          {" "}on {formatWhen(status.last_verified.at)}
        </p>
      )}
      {syncView && isSync && (
        <div className="ttl-guide-bar">
          <button type="button"
            className={`copy-btn${anyUnconfirmed ? " ttl-guide-bar__btn--todo" : ""}`}
            onClick={() => setGuideOpen(true)}>
            Wiring and checking guide
          </button>
          {anyUnconfirmed && (
            <span className="ttl-guide-bar__hint">
              Some lines aren&apos;t confirmed in {systemName(app)} yet
            </span>
          )}
        </div>
      )}
      {syncView && isSync && guideOpen && (
        <SyncGuideModal app={app}
          lines={wired.map(([g, p]) => [g, { ...p, role: pinRole(p) }])}
          onClose={() => setGuideOpen(false)} />
      )}

      <div className="pin-list">
        {!syncView && pins.length === 0 && (
          <p className="no-pins-hint">No pins yet. Press Add pin below.</p>
        )}
        {syncElsewhere.map(([g, p]) => (
          <p key={g} className="field-hint ttl-sync-elsewhere">
            {pinLabel(g)} · {p.label || roleLabel(pinRole(p))}: set up on the External sync tab.
          </p>
        ))}
        {syncView
          ? [...BNC_PINS.map((g) => (ttlCfg.pins?.[g] ? renderCard([g, ttlCfg.pins[g]]) : renderSlot(g))),
            ...pins.filter(([g]) => !onBnc(g)).map(renderCard)]
          : pins.map(renderCard)}
      </div>
      {syncView && isSync && (
        <p className="field-hint">
          A confirmation lasts {CONFIRM_MAX_AGE_DAYS} days, or until the line&apos;s pin, timing mode or
          channel changes.
        </p>
      )}

      {!syncView && (
        <div className="add-pin-row">
          <button type="button" onClick={() => setAdding(true)}>Add pin</button>
        </div>
      )}
      {adding && (
        <AddPinModal
          pins={unassigned}
          options={[...USES, ...MORE].filter((r) => r !== "sync")
            .map((r) => ({ value: r, label: roleLabel(r) }))}
          choiceLabel="Use"
          onAdd={addLine}
          onClose={() => setAdding(false)}
        />
      )}
    </div>
  );
}
