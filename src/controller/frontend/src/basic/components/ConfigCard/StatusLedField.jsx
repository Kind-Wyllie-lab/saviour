// Front-panel status light (module.status_led_pin, src/modules/status_led.py):
// on while recording, slow blink on a hardware fault. Shared by every
// module config card, next to Name / Group.

import { useState } from "react";
import socket from "/src/socket";

// BCM GPIO -> physical header pin (Pi 40-pin header). GPIO0/1 are the HAT
// ID EEPROM lines and are never offered.
const HEADER_PIN = {
  2: 3, 3: 5, 4: 7, 5: 29, 6: 31, 7: 26, 8: 24, 9: 21, 10: 19, 11: 23,
  12: 32, 13: 33, 14: 8, 15: 10, 16: 36, 17: 11, 18: 12, 19: 35, 20: 38,
  21: 40, 22: 15, 23: 16, 24: 18, 25: 22, 26: 37, 27: 13,
};

function statusLedPinValue(v) {
  const n = Number(v);
  return v == null || v === "" || !Number.isInteger(n) || !HEADER_PIN[n] ? "" : String(n);
}

export default function StatusLedField({ value, onChange, moduleId }) {
  const [testing, setTesting] = useState(false);
  const pin = statusLedPinValue(value);
  const test = () => {
    socket.emit("send_command", {
      module_id: moduleId, type: "test_status_led",
      params: { pin: Number(pin), seconds: 3 },
    });
    setTesting(true);
    setTimeout(() => setTesting(false), 3000);
  };
  return (
    <div className="form-field"
         title="LED on while recording, blinking on a hardware fault. Wire GPIO → 330 Ω → LED → GND. Test blinks it fast for 3 s (not while recording).">
      <label>Status LED:</label>
      <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", minWidth: 0, flex: 1 }}>
        <select value={pin} onChange={e => onChange(e.target.value)}
          style={{ flex: 1, minWidth: 0 }}>
          <option value="">None</option>
          {Object.entries(HEADER_PIN).map(([gpio, hp]) => (
            <option key={gpio} value={gpio}>GPIO{gpio} (pin {hp})</option>
          ))}
        </select>
        {moduleId && (
          <button type="button" disabled={!pin || testing} onClick={test}
            title="Blink the LED fast for 3 s"
            style={{ flexShrink: 0, whiteSpace: "nowrap", minWidth: "4.5rem" }}>
            {testing ? "Blinking" : "Test"}
          </button>
        )}
      </div>
    </div>
  );
}
