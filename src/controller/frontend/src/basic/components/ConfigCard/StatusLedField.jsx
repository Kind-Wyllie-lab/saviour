// Front-panel status light (module.status_led_pin, src/modules/status_led.py):
// on while recording, slow blink on a hardware fault. Shared by every
// module config card, next to Name / Group.

// BCM GPIO -> physical header pin (Pi 40-pin header). GPIO0/1 are the HAT
// ID EEPROM lines and are never offered.
const HEADER_PIN = {
  2: 3, 3: 5, 4: 7, 5: 29, 6: 31, 7: 26, 8: 24, 9: 21, 10: 19, 11: 23,
  12: 32, 13: 33, 14: 8, 15: 10, 16: 36, 17: 11, 18: 12, 19: 35, 20: 38,
  21: 40, 22: 15, 23: 16, 24: 18, 25: 22, 26: 37, 27: 13,
};

export function statusLedPinValue(v) {
  const n = Number(v);
  return v == null || v === "" || !Number.isInteger(n) || !HEADER_PIN[n] ? "" : String(n);
}

export default function StatusLedField({ value, onChange }) {
  return (
    <div className="form-field"
         title="LED on while recording, blinking on a hardware fault. Wire GPIO → 330 Ω → LED → GND.">
      <label>Status LED:</label>
      <select value={statusLedPinValue(value)} onChange={e => onChange(e.target.value)}>
        <option value="">None</option>
        {Object.entries(HEADER_PIN).map(([gpio, pin]) => (
          <option key={gpio} value={gpio}>GPIO{gpio} (pin {pin})</option>
        ))}
      </select>
    </div>
  );
}
