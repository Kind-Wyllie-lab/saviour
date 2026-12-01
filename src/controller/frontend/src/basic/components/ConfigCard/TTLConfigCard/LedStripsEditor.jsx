import { useState } from "react";
import socket from "/src/socket";

// The TTL card's LED strips tab (plans/ttl-led-strip.md): addressable
// WS2812B strips driven over SPI from this module, each on its own SPI bus.
// A strip is a line in the Protocol designer ("Light LEDs" steps); here it is
// set up, checked against the TTL pins (a bus's pins can't be TTL pins) and
// lit for a moment to check the wiring.

// The module reports its bus table (led_strip_status.buses); this copy is
// for a module that hasn't yet (src/modules/variants/ttl/led_strip.py).
const FALLBACK_BUSES = {
  spi0: { device: "/dev/spidev0.0", data_gpio: 10, claims: [8, 10, 11], boot_config: ["dtparam=spi=on", "dtoverlay=spi0-1cs,no_miso"] },
  spi1: { device: "/dev/spidev1.0", data_gpio: 20, claims: [18, 19, 20, 21], boot_config: ["dtoverlay=spi1-1cs"] },
  spi3: { device: "/dev/spidev3.0", data_gpio: 6, claims: [4, 5, 6, 7], boot_config: ["dtoverlay=spi3-1cs-pi5"] },
  spi5: { device: "/dev/spidev5.0", data_gpio: 14, claims: [12, 13, 14, 15], boot_config: ["dtoverlay=spi5-1cs-pi5"] },
};
const ORDERS = ["GRB", "RGB", "BRG", "RBG", "GBR", "BGR"];
const NAME_RE = /^[A-Za-z0-9_-]{1,24}$/;

// The TTL pins (form copy) a bus would take over.
function clashes(bus, pins) {
  return (bus?.claims ?? []).filter((g) => Object.prototype.hasOwnProperty.call(pins ?? {}, String(g)));
}

export default function LedStripsEditor({ id, module, ttlCfg, setFormData, loggedIn }) {
  const strips = ttlCfg.led_strips && typeof ttlCfg.led_strips === "object" ? ttlCfg.led_strips : {};
  const status = module.config?.led_strip_status ?? {};
  const buses = status.buses && Object.keys(status.buses).length ? status.buses : FALLBACK_BUSES;
  const orders = module.config?.ttl?._led_strip_orders ?? ORDERS;
  const isRecording = module.status === "RECORDING";
  const [newName, setNewName] = useState("");
  const [test, setTest] = useState({}); // name -> { color, brightness }
  const [testing, setTesting] = useState({}); // name -> true while lit

  const setStrips = (next) => setFormData((prev) => ({ ...prev, ttl: { ...prev.ttl, led_strips: next } }));
  const setStrip = (name, patch) => setStrips({ ...strips, [name]: { ...strips[name], ...patch } });
  const remove = (name) => {
    const next = { ...strips };
    delete next[name];
    setStrips(next);
  };
  const usedBuses = new Set(Object.values(strips).map((s) => s?.bus));
  const freeBus = Object.keys(buses).find((b) => !usedBuses.has(b) && clashes(buses[b], ttlCfg.pins).length === 0)
    ?? Object.keys(buses).find((b) => !usedBuses.has(b)) ?? "spi0";
  const nameProblem = !newName ? null
    : !NAME_RE.test(newName) ? "Letters, digits, - and _ only (up to 24)"
      : strips[newName] ? "There's already a strip with that name" : null;
  const add = () => {
    if (!newName || nameProblem) return;
    setStrips({ ...strips, [newName]: { bus: freeBus, count: 30, order: "GRB", label: "" } });
    setNewName("");
  };

  const runTest = (name) => {
    const t = test[name] ?? {};
    socket.emit("send_command", {
      module_id: id, type: "test_led_strip",
      params: { strip: name, color: t.color ?? "#ffffff", brightness: (t.brightness ?? 100) / 100, seconds: 2 },
    });
    setTesting((prev) => ({ ...prev, [name]: true }));
    setTimeout(() => setTesting((prev) => { const n = { ...prev }; delete n[name]; return n; }), 2000);
  };

  const names = Object.keys(strips).sort();
  const bootLines = [...new Set(names.flatMap((n) => buses[strips[n]?.bus]?.boot_config ?? []))];

  return (
    <div className="ttl-leds">
      <p className="field-hint">
        WS2812B (&quot;NeoPixel&quot;) strips, each on its own SPI bus: the bus shapes the 800 kHz signal in
        hardware and every change is stamped on the PTP clock in the session&apos;s <code>_leds.csv</code>.
        Strips are lines in the Protocol designer (Light LEDs steps).
      </p>

      {names.length === 0 && <div className="no-pins-hint">No LED strips.</div>}

      <div className="pin-list">
        {names.map((name) => {
          const s = strips[name] ?? {};
          const bus = buses[s.bus];
          const clash = clashes(bus, ttlCfg.pins);
          const twin = names.find((o) => o !== name && strips[o]?.bus === s.bus && o < name);
          const open = status.strips?.[name];
          const error = status.errors?.[name];
          const saved = module.config?.ttl?.led_strips?.[name];
          const unsaved = !saved || JSON.stringify(saved) !== JSON.stringify(s);
          const t = test[name] ?? {};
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
                <label>LEDs</label>
                <input type="number" min={1} max={1000} step={1} value={s.count ?? ""}
                  onChange={(e) => setStrip(name, { count: e.target.value === "" ? "" : Number(e.target.value) })} />
              </div>
              <div className="field">
                <label title="The order the strip expects colour bytes in (WS2812B: GRB)">Colour order</label>
                <select value={s.order ?? "GRB"} onChange={(e) => setStrip(name, { order: e.target.value })}>
                  {orders.map((o) => <option key={o} value={o}>{o}</option>)}
                </select>
              </div>
              <div className="field">
                <label title="Run without hardware: frames are kept on the module instead of sent">
                  <input type="checkbox" checked={!!s.mock} onChange={(e) => setStrip(name, { mock: e.target.checked || undefined })} />
                  {" "}Simulated (no strip fitted)
                </label>
              </div>

              {clash.length > 0 && (
                <div className="ttl-lines__problems">
                  ⚠ {s.bus} needs GPIO {clash.join(", ")}, {clash.length === 1 ? "which is a TTL pin" : "which are TTL pins"} (Pins tab): move {clash.length === 1 ? "it" : "them"} or pick another bus.
                </div>
              )}
              {twin && <div className="ttl-lines__problems">⚠ {s.bus} is already used by strip {twin}: one strip per bus.</div>}
              {unsaved ? (
                <div className="field-hint">Save to apply.</div>
              ) : error ? (
                <div className="ttl-lines__problems">✕ {error}</div>
              ) : open ? (
                <div className="ttl-lines__verified">
                  ✓ Open{open.mock ? " (simulated)" : ""}: {open.count} LEDs, data on GPIO {open.data_gpio}
                </div>
              ) : (
                <div className="field-hint">The module hasn&apos;t reported this strip yet.</div>
              )}

              <div className="ttl-led-test">
                <input type="color" value={t.color ?? "#ffffff"} title="Test colour"
                  onChange={(e) => setTest((prev) => ({ ...prev, [name]: { ...t, color: e.target.value } }))} />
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
          <li>Data: the bus&apos;s data GPIO through a 74AHCT125 (or similar) level shifter powered at 5 V, then
            ~330 Ω in series to the strip&apos;s DIN. The Pi&apos;s 3.3 V is below what WS2812Bs need.</li>
          <li>Power: a separate 5 V supply sized for up to 60 mA per LED at full white, 1000 µF across it at the strip;
            its ground joined to the Pi&apos;s. Not from the PoE HAT beyond a handful of LEDs.</li>
          <li>On camera: below full brightness (or any channel below 255) the LEDs dim by their own PWM, which can
            flicker or band at short exposures. Use full channels where onsets are read from video.</li>
          {bootLines.length > 0 && (
            <li>Boot config (<code>/boot/firmware/config.txt</code>, then reboot):{" "}
              {bootLines.map((l) => <code key={l} className="ttl-led-boot">{l}</code>)}</li>
          )}
          <li>Strips longer than ~330 LEDs also need <code>spidev.bufsiz=65536</code> in <code>cmdline.txt</code>.</li>
        </ul>
      </details>
    </div>
  );
}
