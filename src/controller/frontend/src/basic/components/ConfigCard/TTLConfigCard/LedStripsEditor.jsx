import { useEffect, useRef, useState } from "react";
import socket from "/src/socket";
import { BNC } from "/src/basic/utils/ttlApplications";

// The TTL card's LED strips tab (plans/ttl-led-strip.md): addressable
// "NeoPixel" strips (WS2812B RGB, SK6812 RGBW) driven from this module, each
// on its own data pin. A strip is a line in the Protocol designer (Light /
// Flash steps); here it is named, given a pin and an LED count, and lit for a
// moment to check the wiring.
//
// The everyday settings are on the strip's card; the driver (PIO, or an SPI
// bus), device node and simulated mode are under Advanced. On save the
// module writes the boot config the strips need (led_strip.sync_boot_config)
// and reports reboot_required until it restarts: a new strip, or a new LED
// count, starts after a reboot.

// The module reports its tables (led_strip_status.buses / .pio); these copies
// are for a module that hasn't yet.
const FALLBACK_BUSES = {
  spi0: { device: "/dev/spidev0.0", data_gpio: 10, claims: [8, 10, 11] },
  spi1: { device: "/dev/spidev1.0", data_gpio: 20, claims: [18, 19, 20, 21] },
  spi3: { device: "/dev/spidev3.0", data_gpio: 6, claims: [4, 5, 6, 7] },
  spi5: { device: "/dev/spidev5.0", data_gpio: 14, claims: [12, 13, 14, 15] },
};
const FALLBACK_PIO = { gpios: [0, 27], devices: ["/dev/leds0", "/dev/leds1", "/dev/leds2", "/dev/leds3"] };
const ORDERS = ["GRB", "RGB", "BRG", "RBG", "GBR", "BGR", "GRBW", "RGBW", "BRGW", "RBGW", "GBRW", "BGRW"];
// GPIOs offered first for a new strip: clear of the HAT ID EEPROM (0, 1),
// I2C (2, 3), the UART (14, 15) and the SYNC / OPTION BNC pins (26, 19).
const PREFERRED_GPIOS = [4, 5, 6, 12, 13, 16, 20, 21, 22, 23, 24, 25, 27, 17, 18, 7, 8, 9, 10, 11];
const RESERVED = { 0: "HAT EEPROM", 1: "HAT EEPROM", 2: "I2C", 3: "I2C", 14: "UART", 15: "UART" };

const driverOf = (s) => s?.driver || "spi";
const isRgbw = (s) => (driverOf(s) === "pio" ? !!s?.rgbw : String(s?.order ?? "GRB").endsWith("W"));

// What a strip uses (the twin of led_strip.resources): { device, data_gpio, claims }.
function resourcesOf(s, buses) {
  if (driverOf(s) === "pio") {
    const g = Number.isInteger(s?.gpio) ? s.gpio : null;
    return { device: s?.device ?? null, data_gpio: g, claims: g === null ? [] : [g] };
  }
  const bus = buses[s?.bus];
  return bus ? { device: bus.device, data_gpio: bus.data_gpio, claims: bus.claims }
    : { device: null, data_gpio: null, claims: [] };
}

const isTtlPin = (pins, g) => Object.prototype.hasOwnProperty.call(pins ?? {}, String(g));

// PIO devices are numbered by the order of their boot lines (sorted by
// device), so keep them /dev/leds0 upwards with no gap.
function renumberPio(strips, devices) {
  const pio = Object.keys(strips).filter((n) => driverOf(strips[n]) === "pio")
    .sort((a, b) => String(strips[a].device).localeCompare(String(strips[b].device)) || a.localeCompare(b));
  const next = { ...strips };
  pio.forEach((n, i) => { if (devices[i]) next[n] = { ...next[n], device: devices[i] }; });
  return next;
}

function StripStatus({ unsaved, error, open, rebootPending }) {
  if (unsaved) return <span className="led-strip__status led-strip__status--pending">Not saved</span>;
  if (open) return <span className="led-strip__status led-strip__status--ok">● {open.mock ? "Simulated" : "Ready"}</span>;
  if (rebootPending || /reboot the module/.test(error ?? "")) {
    return <span className="led-strip__status led-strip__status--pending">Starts after a reboot</span>;
  }
  if (error) return <span className="led-strip__status led-strip__status--bad" title={error}>✕ Not working</span>;
  return <span className="led-strip__status">Waiting for the module</span>;
}

// Test panel: light one strip or all of them in a colour for a few seconds,
// or only the last LED (is the LED count right?), with the module's reply.
const PRESETS = [
  { key: "red", label: "Red", color: "#ff0000", white: 0 },
  { key: "green", label: "Green", color: "#00ff00", white: 0 },
  { key: "blue", label: "Blue", color: "#0000ff", white: 0 },
  { key: "rgb", label: "White (RGB)", color: "#ffffff", white: 0 },
  { key: "w", label: "White LED", color: "#000000", white: 1, rgbwOnly: true },
];
const PATTERNS = {
  all: "Whole strip",
  last: "Last LED only (checks the LED count)",
  first: "First LED only (checks the data line)",
};

function LedTestPanel({ id, strips, names, status, savedStrips, why }) {
  const [target, setTarget] = useState("all");
  const [preset, setPreset] = useState("red");
  const [custom, setCustom] = useState("#ff8000");
  const [pattern, setPattern] = useState("all");
  const [seconds, setSeconds] = useState(3);
  const [brightness, setBrightness] = useState(100);
  const [lit, setLit] = useState(null);       // { until } while lit
  const [reply, setReply] = useState(null);   // { ok, text }
  const timer = useRef(null);

  useEffect(() => {
    const onResult = (r) => {
      if (r?.module_id !== id) return;
      if (r.result === "success") {
        if (r.command === "stop_led_test") setReply({ ok: true, text: "Strips off." });
        else setReply({ ok: true, text: `Lit ${(r.strips ?? []).map((n) => strips[n]?.label || n).join(", ")} for ${r.seconds} s.` });
      } else {
        setReply({ ok: false, text: r.message || "The module refused the test." });
        setLit(null);
      }
    };
    socket.on("led_test_result", onResult);
    return () => { socket.off("led_test_result", onResult); clearTimeout(timer.current); };
  }, [id, strips]);

  const usable = names.filter((n) => status.strips?.[n] && savedStrips?.[n]);
  const targets = target === "all" ? usable : usable.filter((n) => n === target);
  const anyRgbw = targets.some((n) => isRgbw(strips[n]));
  const p = preset === "custom" ? { color: custom, white: 0 } : PRESETS.find((x) => x.key === preset);
  const blocked = why || (!targets.length ? "No saved, running strip to test" : null);

  const light = () => {
    // One command for every strip: a second test_led_strip would end the first.
    const allRgbw = targets.every((n) => isRgbw(strips[n]));
    socket.emit("send_command", {
      module_id: id, type: "test_led_strip",
      params: { strip: targets, color: p.color, white: anyRgbw ? p.white : 0,
        brightness: brightness / 100, seconds, ...(pattern === "all" ? {} : { only: pattern }) },
    });
    setReply(p.white && !allRgbw ? { ok: true, text: "RGB strips have no white LED: they stay dark." } : null);
    setLit({ until: Date.now() + seconds * 1000 });
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setLit(null), seconds * 1000);
  };
  const off = () => {
    socket.emit("send_command", { module_id: id, type: "stop_led_test", params: {} });
    clearTimeout(timer.current);
    setLit(null);
  };

  return (
    <div className="led-test">
      <div className="led-strip__head">
        <span className="led-test__title">Test</span>
      </div>
      <div className="led-strip__grid">
        <label className="led-strip__field">
          <span>Strip</span>
          <select value={target} onChange={(e) => setTarget(e.target.value)}>
            <option value="all">All strips</option>
            {names.map((n) => (
              <option key={n} value={n} disabled={!usable.includes(n)}>
                {strips[n]?.label || n}{usable.includes(n) ? "" : " (not running)"}
              </option>
            ))}
          </select>
        </label>
        <label className="led-strip__field">
          <span>Show</span>
          <select value={pattern} onChange={(e) => setPattern(e.target.value)}>
            {Object.entries(PATTERNS).map(([k, l]) => <option key={k} value={k}>{l}</option>)}
          </select>
        </label>
        <label className="led-strip__field">
          <span>For</span>
          <select value={seconds} onChange={(e) => setSeconds(Number(e.target.value))}>
            {[1, 3, 5, 10, 30].map((v) => <option key={v} value={v}>{v} s</option>)}
          </select>
        </label>
        <label className="led-strip__field">
          <span>Brightness</span>
          <input type="range" min={5} max={100} step={5} value={brightness}
            onChange={(e) => setBrightness(Number(e.target.value))} title={`${brightness} %`} />
        </label>
      </div>
      <div className="led-test__row">
        <div className="led-test__colors" role="radiogroup" aria-label="Test colour">
          {PRESETS.filter((x) => !x.rgbwOnly || anyRgbw).map((x) => (
            <button key={x.key} type="button" role="radio" aria-checked={preset === x.key}
              className={`led-test__chip${preset === x.key ? " led-test__chip--on" : ""}`}
              onClick={() => setPreset(x.key)} title={x.rgbwOnly ? "The strip's separate white LEDs (RGBW strips)" : x.label}>
              <span className="led-test__dot" style={{ background: x.rgbwOnly ? "#fff8e7" : x.color }} />{x.label}
            </button>
          ))}
          <label className={`led-test__chip${preset === "custom" ? " led-test__chip--on" : ""}`} title="Any colour">
            <input type="color" value={custom} onChange={(e) => { setCustom(e.target.value); setPreset("custom"); }}
              onClick={() => setPreset("custom")} />
            Custom
          </label>
        </div>
        <button type="button" className={`led-test__toggle${lit ? " led-test__toggle--on" : ""}`}
          onClick={lit ? off : light} disabled={lit ? !!why : !!blocked}
          title={lit ? "Turn the strips off now" : blocked ?? `Light it now for ${seconds} s, then off`}>
          {lit ? "On · turn off" : "Light"}
        </button>
      </div>
      {blocked && !lit && <div className="led-test__note">{blocked}</div>}
      {reply && <div className={`led-test__note${reply.ok ? "" : " led-test__note--bad"}`}>{reply.text}</div>}
    </div>
  );
}

export default function LedStripsEditor({ id, module, ttlCfg, setFormData, loggedIn }) {
  const strips = ttlCfg.led_strips && typeof ttlCfg.led_strips === "object" ? ttlCfg.led_strips : {};
  const status = module.config?.led_strip_status ?? {};
  const buses = status.buses && Object.keys(status.buses).length ? status.buses : FALLBACK_BUSES;
  const pio = status.pio?.devices?.length ? status.pio : FALLBACK_PIO;
  const orders = module.config?.ttl?._led_strip_orders ?? ORDERS;
  const isRecording = module.status === "RECORDING";
  const rebootRequired = !!status.reboot_required;
  const [rebooting, setRebooting] = useState(false);

  const setStrips = (next) => setFormData((prev) => ({ ...prev, ttl: { ...prev.ttl, led_strips: next } }));
  const setStrip = (name, patch) => setStrips({ ...strips, [name]: { ...strips[name], ...patch } });
  const remove = (name) => {
    const next = { ...strips };
    delete next[name];
    setStrips(renumberPio(next, pio.devices));
  };
  const names = Object.keys(strips).sort();
  const res = Object.fromEntries(names.map((n) => [n, resourcesOf(strips[n], buses)]));
  const ownerOf = (g, except) => names.find((n) => n !== except && res[n].claims.includes(g));
  const [lo, hi] = pio.gpios ?? [0, 27];
  const gpioChoices = Array.from({ length: hi - lo + 1 }, (_, i) => lo + i);
  const pioCount = names.filter((n) => driverOf(strips[n]) === "pio").length;
  const canAdd = pioCount < pio.devices.length;

  const add = () => {
    if (!canAdd) return;
    let k = names.length + 1;
    while (strips[`strip${k}`]) k += 1;
    const used = new Set(names.flatMap((n) => res[n].claims));
    const gpio = PREFERRED_GPIOS.find((g) => g >= lo && g <= hi && !used.has(g) && !isTtlPin(ttlCfg.pins, g)) ?? null;
    const usedDevices = new Set(names.map((n) => res[n].device));
    const device = pio.devices.find((d) => !usedDevices.has(d));
    setStrips({ ...strips, [`strip${k}`]: { driver: "pio", gpio: gpio ?? lo, device, count: 60, rgbw: false, label: `LED strip ${k}` } });
  };
  // Switch a strip's driver, keeping its count, label and kind (RGB/RGBW).
  const setDriver = (name, driver) => {
    const s = strips[name] ?? {};
    if (driverOf(s) === driver) return;
    const others = names.filter((n) => n !== name);
    const otherDevices = new Set(others.map((n) => res[n].device));
    const otherGpios = new Set(others.flatMap((n) => res[n].claims));
    const keep = { count: s.count, label: s.label, ...(s.mock ? { mock: true } : {}) };
    const next = { ...strips, [name]: driver === "pio"
      ? { driver: "pio", gpio: PREFERRED_GPIOS.find((g) => !otherGpios.has(g) && !isTtlPin(ttlCfg.pins, g)) ?? 4,
        device: pio.devices.find((d) => !otherDevices.has(d)) ?? pio.devices[0], rgbw: isRgbw(s), ...keep }
      : { driver: "spi", bus: Object.keys(buses).find((b) => !otherDevices.has(buses[b].device)) ?? "spi0",
        order: isRgbw(s) ? "GRBW" : "GRB", ...keep } };
    setStrips(renumberPio(next, pio.devices));
  };
  const setKind = (name, rgbw) => {
    const s = strips[name] ?? {};
    if (driverOf(s) === "pio") setStrip(name, { rgbw });
    else {
      const base = String(s.order ?? "GRB").replace(/W$/, "");
      setStrip(name, { order: rgbw ? `${base}W` : base });
    }
  };

  const reboot = () => {
    if (!window.confirm(`Reboot ${module.name || id} now? It is back in about a minute.`)) return;
    socket.emit("send_command", { module_id: id, type: "reboot", params: {} });
    setRebooting(true);
  };

  return (
    <div className="led-strips">
      <p className="led-strips__intro">
        Addressable LED strips (NeoPixels), each on its own data pin. Protocols light or flash them;
        every change is logged with its PTP time.
      </p>

      {rebootRequired && (
        <div className="led-strips__reboot">
          <span>The module&apos;s boot settings changed for these strips. Reboot it to start them.</span>
          <button type="button" className="led-strips__reboot-btn" onClick={reboot}
            disabled={!loggedIn || isRecording || rebooting}
            title={!loggedIn ? "Sign in as admin" : isRecording ? "Not while recording" : undefined}>
            {rebooting ? "Rebooting…" : "Reboot module"}
          </button>
        </div>
      )}

      {names.length === 0 && <div className="led-strips__empty">No LED strips yet.</div>}

      {names.length > 0 && (
        <LedTestPanel id={id} strips={strips} names={names} status={status}
          savedStrips={module.config?.ttl?.led_strips}
          why={!loggedIn ? "Sign in as admin to test" : isRecording ? "Not while recording"
            : !module.online ? "The module is offline" : null} />
      )}

      <div className="led-strips__list">
        {names.map((name) => {
          const s = strips[name] ?? {};
          const driver = driverOf(s);
          const r = res[name];
          const clash = r.claims.filter((g) => isTtlPin(ttlCfg.pins, g));
          const shared = r.claims.filter((g) => ownerOf(g, name));
          const open = status.strips?.[name];
          const saved = module.config?.ttl?.led_strips?.[name];
          const unsaved = !saved || JSON.stringify(saved) !== JSON.stringify(s);
          const error = unsaved ? null : status.errors?.[name];
          const rgbw = isRgbw(s);
          const swatch = open ? "#5dba72" : "#888";
          return (
            <div key={name} className="led-strip">
              <div className="led-strip__head">
                <span className="led-strip__swatch" style={{ background: swatch }} />
                <input className="led-strip__name" type="text" value={s.label ?? ""} placeholder={name}
                  aria-label="Strip name" title="The name protocols show for this strip"
                  onChange={(e) => setStrip(name, { label: e.target.value })} />
                <StripStatus unsaved={unsaved} error={error} open={open} rebootPending={rebootRequired && !open} />
                <button type="button" className="btn-remove" title="Remove this strip" onClick={() => remove(name)}>✕</button>
              </div>

              <div className="led-strip__grid">
                {driver === "pio" ? (
                  <label className="led-strip__field">
                    <span>Data pin</span>
                    <select value={Number.isInteger(s.gpio) ? s.gpio : ""}
                      onChange={(e) => setStrip(name, { gpio: Number(e.target.value) })}>
                      {!Number.isInteger(s.gpio) && <option value="">—</option>}
                      {gpioChoices.map((g) => {
                        const why = BNC[g] ? BNC[g].label : isTtlPin(ttlCfg.pins, g) ? "TTL pin" : ownerOf(g, name) ? (strips[ownerOf(g, name)]?.label || ownerOf(g, name)) : RESERVED[g];
                        return <option key={g} value={g} disabled={!!why && g !== s.gpio && !RESERVED[g]}>GPIO {g}{why ? ` · ${why}` : ""}</option>;
                      })}
                    </select>
                  </label>
                ) : (
                  <label className="led-strip__field">
                    <span>SPI bus</span>
                    <select value={s.bus ?? ""} onChange={(e) => setStrip(name, { bus: e.target.value })}>
                      {!buses[s.bus] && <option value={s.bus ?? ""}>{s.bus ?? "—"}</option>}
                      {Object.entries(buses).map(([b, info]) => (
                        <option key={b} value={b}>{b} · data GPIO {info.data_gpio}</option>
                      ))}
                    </select>
                  </label>
                )}
                <label className="led-strip__field">
                  <span>LEDs</span>
                  <input type="number" min={1} max={1000} step={1} value={s.count ?? ""}
                    title="How many LEDs the strip has (a change needs a reboot)"
                    onChange={(e) => setStrip(name, { count: e.target.value === "" ? "" : Number(e.target.value) })} />
                </label>
                <label className="led-strip__field">
                  <span>Type</span>
                  <select value={rgbw ? "rgbw" : "rgb"} onChange={(e) => setKind(name, e.target.value === "rgbw")}>
                    <option value="rgb">RGB (WS2812B)</option>
                    <option value="rgbw">RGBW (SK6812)</option>
                  </select>
                </label>
              </div>

              {clash.length > 0 && (
                <div className="led-strip__problem">
                  GPIO {clash.join(", ")} {clash.length === 1 ? "is" : "are"} also a TTL pin (GPIO tab): move it or pick another {driver === "spi" ? "bus" : "pin"}.
                </div>
              )}
              {shared.length > 0 && (
                <div className="led-strip__problem">
                  GPIO {shared.join(", ")} is already used by {strips[ownerOf(shared[0], name)]?.label || ownerOf(shared[0], name)}: one strip a pin.
                </div>
              )}
              {error && !/reboot the module/.test(error) && <div className="led-strip__problem">{error}</div>}

              <details className="led-strip__advanced">
                <summary>Advanced</summary>
                <div className="led-strip__grid">
                  <label className="led-strip__field">
                    <span>Driver</span>
                    <select value={driver} onChange={(e) => setDriver(name, e.target.value)}
                      title="PIO: the kernel's ws2812-pio driver, any GPIO, up to four strips. SPI: one SPI bus a strip, which takes the bus's other pins too">
                      <option value="pio">PIO (any pin)</option>
                      <option value="spi">SPI bus</option>
                    </select>
                  </label>
                  {driver === "spi" && (
                    <label className="led-strip__field">
                      <span>Colour order</span>
                      <select value={s.order ?? "GRB"} onChange={(e) => setStrip(name, { order: e.target.value })}>
                        {orders.map((o) => <option key={o} value={o}>{o}</option>)}
                      </select>
                    </label>
                  )}
                  <label className="led-strip__check">
                    <input type="checkbox" checked={!!s.mock} onChange={(e) => setStrip(name, { mock: e.target.checked || undefined })} />
                    Simulated (no strip fitted)
                  </label>
                </div>
                <div className="led-strip__meta">
                  ID in protocols <code>{name}</code>
                  {r.device && <> · device <code>{r.device}</code></>}
                  {open && <> · running: {open.count} {open.rgbw ? "RGBW" : "RGB"} LEDs on GPIO {open.data_gpio}</>}
                </div>
              </details>
            </div>
          );
        })}
      </div>

      <button type="button" className="led-strips__add" onClick={add} disabled={!canAdd}
        title={canAdd ? undefined : `Up to ${pio.devices.length} strips on PIO`}>
        + Add LED strip
      </button>

      <details className="led-strips__wiring">
        <summary>Wiring</summary>
        <ul>
          <li>Data: the GPIO through a 74AHCT125 (or similar) level shifter powered at 5 V, then ~330 Ω in series to
            the strip&apos;s DIN (the end its arrows point away from).</li>
          <li>Power: a separate 5 V supply, up to 60 mA per LED at full white (more for RGBW), 1000 µF across it at
            the strip, its ground joined to the Pi&apos;s.</li>
          <li>On camera: below full brightness the LEDs dim by their own PWM, which can flicker or band at short
            exposures. Use full channels where onsets are read from video.</li>
          <li>RGB or RGBW? If white looks right but solid red shows a shifting multicolour pattern, the strip is
            RGBW. A uniform wrong colour is a colour order problem (Advanced, SPI only).</li>
        </ul>
      </details>
    </div>
  );
}
