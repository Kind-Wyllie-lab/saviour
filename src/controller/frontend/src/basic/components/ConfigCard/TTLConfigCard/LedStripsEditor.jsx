import { useState } from "react";
import socket from "/src/socket";

// The TTL card's LED strips tab (plans/ttl-led-strip.md): addressable
// "NeoPixel" strips (WS2812B RGB, SK6812 RGBW) driven from this module. A
// strip is a line in the Protocol designer ("Light LEDs" steps); here it is
// set up, checked against the TTL pins (a strip's pins can't be TTL pins) and
// lit for a moment to check the wiring.
//
// Two drivers (src/modules/variants/ttl/led_strip.py):
// - PIO (preferred): the kernel's ws2812-pio overlay on the RP1's PIO block.
//   Any GPIO 0-27, up to four strips (/dev/leds0-3), RGBW with rgbw=on.
// - SPI: one SPI bus a strip; the bus's other pins are taken too.

// The module reports its tables (led_strip_status.buses / .pio); these copies
// are for a module that hasn't yet.
const FALLBACK_BUSES = {
  spi0: { device: "/dev/spidev0.0", data_gpio: 10, claims: [8, 10, 11], boot_config: ["dtparam=spi=on", "dtoverlay=spi0-1cs,no_miso"] },
  spi1: { device: "/dev/spidev1.0", data_gpio: 20, claims: [18, 19, 20, 21], boot_config: ["dtoverlay=spi1-1cs"] },
  spi3: { device: "/dev/spidev3.0", data_gpio: 6, claims: [4, 5, 6, 7], boot_config: ["dtoverlay=spi3-1cs-pi5"] },
  spi5: { device: "/dev/spidev5.0", data_gpio: 14, claims: [12, 13, 14, 15], boot_config: ["dtoverlay=spi5-1cs-pi5"] },
};
const FALLBACK_PIO = { gpios: [0, 27], devices: ["/dev/leds0", "/dev/leds1", "/dev/leds2", "/dev/leds3"] };
const ORDERS = ["GRB", "RGB", "BRG", "RBG", "GBR", "BGR", "GRBW", "RGBW", "BRGW", "RBGW", "GBRW", "BGRW"];
const NAME_RE = /^[A-Za-z0-9_-]{1,24}$/;
// GPIOs offered first for a new PIO strip: clear of I2C (2, 3), the HAT ID
// EEPROM (0, 1) and the UART (14, 15).
const PREFERRED_GPIOS = [4, 5, 6, 12, 13, 16, 20, 21, 22, 23, 24, 25, 27, 26, 17, 18, 19, 7, 8, 9, 10, 11];

const driverOf = (s) => s?.driver || "spi";
const isRgbw = (s) => (driverOf(s) === "pio" ? !!s?.rgbw : String(s?.order ?? "GRB").endsWith("W"));

// The twin of led_strip.pio_boot_line.
const pioBootLine = (gpio, count, rgbw) =>
  `dtoverlay=ws2812-pio,gpio=${gpio},num_leds=${count},brightness=255${rgbw ? ",rgbw=on" : ""}`;

// What a strip uses (the twin of led_strip.resources): { device, data_gpio,
// claims, boot_config }; nulls for settings that don't say yet.
function resourcesOf(s, buses) {
  if (driverOf(s) === "pio") {
    const g = Number.isInteger(s?.gpio) ? s.gpio : null;
    return { device: s?.device ?? null, data_gpio: g, claims: g === null ? [] : [g],
      boot_config: g === null ? [] : [pioBootLine(g, s?.count ?? "?", !!s?.rgbw)] };
  }
  const bus = buses[s?.bus];
  return bus ? { device: bus.device, data_gpio: bus.data_gpio, claims: bus.claims, boot_config: bus.boot_config }
    : { device: null, data_gpio: null, claims: [], boot_config: [] };
}

// The TTL pins (form copy) among *claims*.
function ttlClashes(claims, pins) {
  return (claims ?? []).filter((g) => Object.prototype.hasOwnProperty.call(pins ?? {}, String(g)));
}

export default function LedStripsEditor({ id, module, ttlCfg, setFormData, loggedIn }) {
  const strips = ttlCfg.led_strips && typeof ttlCfg.led_strips === "object" ? ttlCfg.led_strips : {};
  const status = module.config?.led_strip_status ?? {};
  const buses = status.buses && Object.keys(status.buses).length ? status.buses : FALLBACK_BUSES;
  const pio = status.pio?.devices?.length ? status.pio : FALLBACK_PIO;
  const orders = module.config?.ttl?._led_strip_orders ?? ORDERS;
  const isRecording = module.status === "RECORDING";
  const [newName, setNewName] = useState("");
  const [test, setTest] = useState({}); // name -> { color, brightness, white }
  const [testing, setTesting] = useState({}); // name -> true while lit

  const setStrips = (next) => setFormData((prev) => ({ ...prev, ttl: { ...prev.ttl, led_strips: next } }));
  const setStrip = (name, patch) => setStrips({ ...strips, [name]: { ...strips[name], ...patch } });
  const remove = (name) => {
    const next = { ...strips };
    delete next[name];
    setStrips(next);
  };
  const names = Object.keys(strips).sort();
  const res = Object.fromEntries(names.map((n) => [n, resourcesOf(strips[n], buses)]));
  const usedGpios = new Set(names.flatMap((n) => res[n].claims));
  const usedDevices = new Set(names.map((n) => res[n].device));
  const [lo, hi] = pio.gpios ?? [0, 27];
  const gpioChoices = Array.from({ length: hi - lo + 1 }, (_, i) => lo + i);
  const freeGpio = (taken) => PREFERRED_GPIOS.find((g) => g >= lo && g <= hi && !taken.has(g)
    && ttlClashes([g], ttlCfg.pins).length === 0) ?? null;
  const freeDevice = pio.devices.find((d) => !usedDevices.has(d)) ?? null;
  const freeBus = Object.keys(buses).find((b) => !usedDevices.has(buses[b].device)
    && ttlClashes(buses[b].claims, ttlCfg.pins).length === 0
    && !buses[b].claims.some((g) => usedGpios.has(g)))
    ?? Object.keys(buses).find((b) => !usedDevices.has(buses[b].device)) ?? "spi0";
  const nameProblem = !newName ? null
    : !NAME_RE.test(newName) ? "Letters, digits, - and _ only (up to 24)"
      : strips[newName] ? "There's already a strip with that name" : null;
  const add = () => {
    if (!newName || nameProblem) return;
    const strip = freeDevice
      ? { driver: "pio", gpio: freeGpio(usedGpios) ?? 4, device: freeDevice, count: 30, rgbw: false, label: "" }
      : { driver: "spi", bus: freeBus, count: 30, order: "GRB", label: "" };
    setStrips({ ...strips, [newName]: strip });
    setNewName("");
  };
  // Switch a strip's driver, keeping its count, label and kind (RGB/RGBW).
  const setDriver = (name, driver) => {
    const s = strips[name] ?? {};
    if (driverOf(s) === driver) return;
    const others = new Set(names.filter((n) => n !== name).flatMap((n) => res[n].claims));
    const otherDevices = new Set(names.filter((n) => n !== name).map((n) => res[n].device));
    const keep = { count: s.count, label: s.label, ...(s.mock ? { mock: true } : {}) };
    setStrips({ ...strips, [name]: driver === "pio"
      ? { driver: "pio", gpio: freeGpio(others) ?? 4,
        device: pio.devices.find((d) => !otherDevices.has(d)) ?? pio.devices[0], rgbw: isRgbw(s), ...keep }
      : { driver: "spi", bus: Object.keys(buses).find((b) => !otherDevices.has(buses[b].device)) ?? "spi0",
        order: isRgbw(s) ? "GRBW" : "GRB", ...keep } });
  };

  const runTest = (name) => {
    const t = test[name] ?? {};
    socket.emit("send_command", {
      module_id: id, type: "test_led_strip",
      params: { strip: name, color: t.color ?? "#ffffff", brightness: (t.brightness ?? 100) / 100,
        white: isRgbw(strips[name]) ? (t.white ?? 0) / 100 : 0, seconds: 2 },
    });
    setTesting((prev) => ({ ...prev, [name]: true }));
    setTimeout(() => setTesting((prev) => { const n = { ...prev }; delete n[name]; return n; }), 2000);
  };

  // Boot lines: SPI lines once each; PIO lines in device order, since the
  // overlay lines number the devices (the first makes /dev/leds0).
  const pioNames = names.filter((n) => driverOf(strips[n]) === "pio")
    .sort((a, b) => String(res[a].device).localeCompare(String(res[b].device)));
  const spiLines = [...new Set(names.filter((n) => driverOf(strips[n]) === "spi").flatMap((n) => res[n].boot_config))];
  const pioLines = pioNames.flatMap((n) => res[n].boot_config);
  const pioGap = pioNames.some((n, i) => res[n].device !== pio.devices[i]);

  return (
    <div className="ttl-leds">
      <p className="field-hint">
        Addressable (&quot;NeoPixel&quot;) strips: WS2812B (RGB) or SK6812 (RGBW). The Pi 5 shapes the 800 kHz
        signal in hardware (PIO block, or an SPI bus) and every change is stamped on the PTP clock in the
        session&apos;s <code>_leds.csv</code>. Strips are lines in the Protocol designer (Light LEDs steps).
      </p>

      {names.length === 0 && <div className="no-pins-hint">No LED strips.</div>}

      <div className="pin-list">
        {names.map((name) => {
          const s = strips[name] ?? {};
          const driver = driverOf(s);
          const r = res[name];
          const clash = ttlClashes(r.claims, ttlCfg.pins);
          const sharedWith = names.find((o) => o < name && (res[o].device === r.device
            || res[o].claims.some((g) => r.claims.includes(g))));
          const open = status.strips?.[name];
          const error = status.errors?.[name];
          const saved = module.config?.ttl?.led_strips?.[name];
          const unsaved = !saved || JSON.stringify(saved) !== JSON.stringify(s);
          const t = test[name] ?? {};
          const rgbw = isRgbw(s);
          const canTest = loggedIn && !isRecording && module.online && open && !unsaved;
          return (
            <div key={name} className="pin-card pin-card--output ttl-led-card">
              <div className="pin-card-header">
                <span className="pin-label">{s.label || name}</span>
                <span className="pin-type-badge badge--output">LED strip{s.label ? ` · ${name}` : ""}</span>
                <button type="button" className="btn-remove" title="Remove this strip" onClick={() => remove(name)}>✕</button>
              </div>
              <div className="field">
                <label>Label</label>
                <input type="text" value={s.label ?? ""} placeholder="e.g. Left cue light (the name in protocols)"
                  onChange={(e) => setStrip(name, { label: e.target.value })} />
              </div>
              <div className="field">
                <label title="PIO: the kernel's ws2812-pio driver, any GPIO, up to four strips. SPI: one SPI bus a strip, which takes the bus's other pins too">Driver</label>
                <select value={driver} onChange={(e) => setDriver(name, e.target.value)}>
                  <option value="pio">PIO (ws2812-pio)</option>
                  <option value="spi">SPI bus</option>
                </select>
              </div>
              {driver === "pio" ? (
                <>
                  <div className="field">
                    <label title="The GPIO the strip's DIN is wired to (through the level shifter)">Data GPIO</label>
                    <select value={Number.isInteger(s.gpio) ? s.gpio : ""}
                      onChange={(e) => setStrip(name, { gpio: Number(e.target.value) })}>
                      {!Number.isInteger(s.gpio) && <option value="">—</option>}
                      {gpioChoices.map((g) => <option key={g} value={g}>GPIO {g}</option>)}
                    </select>
                  </div>
                  <div className="field">
                    <label title="The device node the overlay makes for this strip: the first ws2812-pio line in config.txt is /dev/leds0, the next /dev/leds1, ...">Device</label>
                    <select value={s.device ?? ""} onChange={(e) => setStrip(name, { device: e.target.value })}>
                      {!pio.devices.includes(s.device) && <option value={s.device ?? ""}>{s.device ?? "—"}</option>}
                      {pio.devices.map((d) => <option key={d} value={d}>{d}</option>)}
                    </select>
                  </div>
                  <div className="field">
                    <label title="SK6812 RGBW strips have a fourth, white element; they need rgbw=on in the overlay line">
                      <input type="checkbox" checked={!!s.rgbw} onChange={(e) => setStrip(name, { rgbw: e.target.checked })} />
                      {" "}RGBW (white element)
                    </label>
                  </div>
                </>
              ) : (
                <>
                  <div className="field">
                    <label title="The SPI bus driving the strip; its data line is the bus's MOSI pin">SPI bus</label>
                    <select value={s.bus ?? ""} onChange={(e) => setStrip(name, { bus: e.target.value })}>
                      {!buses[s.bus] && <option value={s.bus ?? ""}>{s.bus ?? "—"} (unknown)</option>}
                      {Object.entries(buses).map(([b, info]) => (
                        <option key={b} value={b}>
                          {b}: data on GPIO {info.data_gpio} (uses GPIO {info.claims.join(", ")})
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="field">
                    <label title="The order the strip expects colour bytes in (WS2812B: GRB; SK6812 RGBW: GRBW)">Colour order</label>
                    <select value={s.order ?? "GRB"} onChange={(e) => setStrip(name, { order: e.target.value })}>
                      {orders.map((o) => <option key={o} value={o}>{o}{o.endsWith("W") ? " (RGBW)" : ""}</option>)}
                    </select>
                  </div>
                </>
              )}
              <div className="field">
                <label title={driver === "pio" ? "Must match num_leds in the strip's overlay line (change both, then reboot)" : undefined}>LEDs</label>
                <input type="number" min={1} max={1000} step={1} value={s.count ?? ""}
                  onChange={(e) => setStrip(name, { count: e.target.value === "" ? "" : Number(e.target.value) })} />
              </div>
              <div className="field">
                <label title="Run without hardware: frames are kept on the module instead of sent">
                  <input type="checkbox" checked={!!s.mock} onChange={(e) => setStrip(name, { mock: e.target.checked || undefined })} />
                  {" "}Simulated (no strip fitted)
                </label>
              </div>

              {clash.length > 0 && (
                <div className="ttl-lines__problems">
                  ⚠ {driver === "spi" ? s.bus : "This strip"} needs GPIO {clash.join(", ")}, {clash.length === 1 ? "which is a TTL pin" : "which are TTL pins"} (Pins tab): move {clash.length === 1 ? "it" : "them"} or pick {driver === "spi" ? "another bus" : "another GPIO"}.
                </div>
              )}
              {sharedWith && (
                <div className="ttl-lines__problems">
                  ⚠ Strip {sharedWith} already uses {res[sharedWith].device === r.device ? r.device : `GPIO ${r.claims.filter((g) => res[sharedWith].claims.includes(g)).join(", ")}`}: one strip each.
                </div>
              )}
              {unsaved ? (
                <div className="field-hint">Save to apply.</div>
              ) : error ? (
                <div className="ttl-lines__problems">✕ {error}</div>
              ) : open ? (
                <div className="ttl-lines__verified">
                  ✓ Open{open.mock ? " (simulated)" : ""}: {open.count} {open.rgbw ? "RGBW " : ""}LEDs, data on GPIO {open.data_gpio}
                </div>
              ) : (
                <div className="field-hint">The module hasn&apos;t reported this strip yet.</div>
              )}

              <div className="ttl-led-test">
                <input type="color" value={t.color ?? "#ffffff"} title="Test colour"
                  onChange={(e) => setTest((prev) => ({ ...prev, [name]: { ...t, color: e.target.value } }))} />
                {rgbw && (
                  <>
                    <span className="field-hint">W</span>
                    <input type="number" min={0} max={100} step={1} value={t.white ?? 0} title="Test white element (%)"
                      style={{ width: "4.5em" }}
                      onChange={(e) => setTest((prev) => ({ ...prev, [name]: { ...t, white: Math.min(100, Math.max(0, Number(e.target.value) || 0)) } }))} />
                    <span className="field-hint">%</span>
                  </>
                )}
                <input type="number" min={1} max={100} step={1} value={t.brightness ?? 100} title="Test brightness (%)"
                  style={{ width: "4.5em" }}
                  onChange={(e) => setTest((prev) => ({ ...prev, [name]: { ...t, brightness: Number(e.target.value) || 1 } }))} />
                <span className="field-hint">%</span>
                <button type="button" className={`btn-test-pin${testing[name] ? " btn-test-pin--active" : ""}`}
                  disabled={!canTest}
                  title={!loggedIn ? "Sign in as admin" : isRecording ? "Recording"
                    : unsaved ? "Save first" : !open ? "The strip isn't open" : "Light the whole strip for 2 s"}
                  onClick={() => runTest(name)}>
                  {testing[name] ? "Lit…" : "Light 2 s"}
                </button>
              </div>
            </div>
          );
        })}
      </div>

      <div className="add-pin-row">
        <input type="text" value={newName} placeholder="New strip name, e.g. left" maxLength={24}
          onChange={(e) => setNewName(e.target.value.trim())}
          onKeyDown={(e) => { if (e.key === "Enter") add(); }} />
        <button type="button" disabled={!newName || !!nameProblem} onClick={add}>+ Add LED strip</button>
        {nameProblem && <span className="field-hint">{nameProblem}</span>}
      </div>

      <details className="ttl-line-timing">
        <summary>Wiring</summary>
        <ul className="field-hint ttl-led-wiring">
          <li>Data: the strip&apos;s data GPIO through a 74AHCT125 (or similar) level shifter powered at 5 V, then
            ~330 Ω in series to the strip&apos;s DIN (the end its arrows point away from). The Pi&apos;s 3.3 V is
            at or below the logic-high threshold of WS2812B and SK6812 LEDs.</li>
          <li>Power: a separate 5 V supply sized for up to 60 mA per LED at full white (more for RGBW with W on too; check the strip&apos;s datasheet),
            1000 µF across it at the strip; its ground joined to the Pi&apos;s. Not from the PoE HAT beyond a handful of LEDs.</li>
          <li>On camera: below full brightness (or any channel below 255) the LEDs dim by their own PWM, which can
            flicker or band at short exposures. Use full channels where onsets are read from video.</li>
          <li>RGB or RGBW? If &quot;Light 2 s&quot; in white looks right but solid red shows a multicolour pattern
            that shifts along the strip, the strip is RGBW: tick RGBW (PIO) or pick a …W order (SPI). A wrong
            colour order gives one uniform wrong colour instead.</li>
          {(spiLines.length > 0 || pioLines.length > 0) && (
            <li>Boot config: after saving, run <code>sudo saviour-config --apply-led-strips</code> on the
              module and reboot it; that writes these lines into <code>/boot/firmware/config.txt</code>:{" "}
              {spiLines.map((l) => <code key={l} className="ttl-led-boot">{l}</code>)}
              {pioLines.map((l) => <code key={l} className="ttl-led-boot">{l}</code>)}
              {pioLines.length > 0 && (
                <span>{" "}PIO lines in this order: the first makes /dev/leds0, the next /dev/leds1.
                  {" "}num_leds must match the LED count.
                  {pioGap && " ⚠ The devices picked above skip a number, so they won't match these lines: pick /dev/leds0 upwards."}</span>
              )}
            </li>
          )}
          {names.some((n) => driverOf(strips[n]) === "spi") && (
            <li>SPI strips longer than ~330 RGB (~250 RGBW) LEDs also need <code>spidev.bufsiz=65536</code> in <code>cmdline.txt</code>.</li>
          )}
        </ul>
      </details>
    </div>
  );
}
