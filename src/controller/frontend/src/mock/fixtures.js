// Hand-maintained fake backend state for mock mode (npm run dev:mock).
//
// This is deliberately NOT a faithful mirror of every controller response --
// it's "enough to render and click through the main pages of every variant
// without a Pi". Shapes track what the frontend actually reads; when you hit
// a gap, the mock logs `[mock] unhandled: <event>` to the console -- add the
// event to ROUTER in socketMock.js and any data it needs here.
//
// Edit freely to reproduce a state you're working on (a module in fault, a
// session mid-recording, a full disk, ...). Nothing here ships in a real
// build -- socketMock.js is only imported when VITE_MOCK=1.

import { LIGHTING_ID, lightingState, makeLightingModule } from "./lightingMock";
import { habitatHealth, habitatModules } from "./habitatSim/fleet";
import { rigDefaults } from "./rigMock";

const HABITAT = import.meta.env.VITE_VARIANT === "habitat";

const now = () => Date.now() / 1000;

// ── Modules ────────────────────────────────────────────────────────────────
// A dual_camera Pi (plans/dual-camera-module.md): one module per camera on
// one IP, camera 1's preview on 8081 (streamUrls.cameraPort), the type's
// per-camera caps in its config. Camera 1 shows a save the module refused.
function makeDualCameraPi() {
  const camera = (name, extra = {}) => ({
    module: { name, group: "camera" },
    camera: { width: 2304, height: 1296, fps: 30, sensor_mode_index: 1, sync_mode: "none",
              bitrate_mb: 2, overlay_timestamp: true, _max_pixel_rate: 2304 * 1296 * 30,
              _max_fps: 60, ...extra },
  });
  const base = {
    type: "dual_camera", ip: "10.0.0.24", online: true, ready: true,
    checks: { _check_picam: [true, "imx708_wide_noir present"], _check_ptp: [true, "PTP locked"] },
    group: "camera", version: "v0.6.1-mock",
  };
  return {
    "dual_camera_7a3fc0": {
      ...base, id: "dual_camera_7a3fc0", name: "Box top", status: "READY",
      config_sync_status: "SYNCED", config: camera("Box top"),
    },
    "dual_camera_7a3fc1": {
      ...base, id: "dual_camera_7a3fc1", name: "Box side", status: "READY",
      config_sync_status: "FAILED",
      config_sync_error: "1920x1080 at 60 fps is over this Pi's per-camera limit (two cameras share one Pi); at this size the most is 43 fps",
      config: camera("Box side", { width: 1920, height: 1080 }),
    },
  };
}
// status: READY | RECORDING | NOT_READY | OFFLINE | FAULT
function makeModules() {
  // The habitat build gets the simulated habitat (habitatSim/): 16 cameras,
  // 4 microphone modules x 4 AudioMoths, the RFID gate bus, the lights.
  if (HABITAT) return { [LIGHTING_ID]: makeLightingModule(), ...habitatModules() };
  return {
    // The lights also in the basic build (the default dev:mock one).
    ...(["basic", undefined].includes(import.meta.env.VITE_VARIANT)
      ? { [LIGHTING_ID]: makeLightingModule(), ...makeDualCameraPi() } : {}),
    "camera-module-a1b2": {
      id: "camera-module-a1b2",
      name: "Home",
      type: "camera",
      ip: "10.0.0.21",
      status: "READY",
      online: true,
      ready: true,
      checks: { _check_picam: [true, "imx708 present"], _check_ptp: [true, "PTP locked"] },
      group: "cameras",
      version: "v0.6.1-mock",
      config_sync_status: "SYNCED",
      config: {
        module: { name: "Home", group: "cameras" },
        camera: { width: 1280, height: 720, fps: 30, manual_exposure: false, gain: 1.0,
                  sync_mode: "server" },
      },
    },
    "camera-module-c3d4": {
      id: "camera-module-c3d4",
      name: "Arena",
      type: "camera",
      ip: "10.0.0.22",
      status: "RECORDING",
      online: true,
      ready: true,
      checks: { _check_picam: [true, "imx708 present"], _check_ptp: [true, "PTP locked"] },
      group: "cameras",
      version: "v0.6.1-mock",
      config_sync_status: "SYNCED",
      config: {
        module: { name: "Arena", group: "cameras" },
        camera: { width: 1920, height: 1080, fps: 30, manual_exposure: true, exposure_time: 8000,
                  gain: 2.0, sync_mode: "none" },
      },
    },
    "microphone-module-e5f6": {
      id: "microphone-module-e5f6",
      name: "Ceiling mic",
      type: "microphone",
      ip: "10.0.0.31",
      status: "NOT_READY",
      online: true,
      ready: false,
      checks: { _check_audiomoths: [false, "No AudioMoth microphones detected"] },
      hardware_fault: "No AudioMoth microphones detected",
      group: "microphones",
      version: "v0.6.1-mock",
      config_sync_status: "SYNCED",
      // Enough for the Sync tab: one AudioMoth calibrated 3 days ago, one
      // from the first (bare-number) calibrations, one never calibrated.
      config: {
        module: { name: "Ceiling mic", group: "microphones" },
        audiomoth: { sample_rate: 192000, gain: 2, filter_type: "none" },
        microphone: { block_size: 32768, frame_num: 32768, latency_probe: true },
        monitoring: { enabled: true, freq_lo_hz: 15000, freq_hi_hz: 96000, time_window_s: 3,
                      peak_hold_s: 2, plot_mode: "spectrogram", freq_range: "band",
                      layout: "stacked", colormap: "inferno", colormap_stops: [],
                      colour_mode: "bands",
                      call_bands: [
                        { id: "rat_alarm", label: "Aversive (22 kHz)", lo_hz: 18000,
                          hi_hz: 32000, palette: "band_orange", enabled: true },
                        { id: "rat_appetitive", label: "Appetitive (50 kHz)", lo_hz: 45000,
                          hi_hz: 96000, palette: "band_blue", enabled: true },
                      ] },
        sync_pulse: { buzzer_pin: 17, led_pin: 27, drive: "pwm", tone_hz: 25000,
                      pulse_ms: 50, mic_distance_m: 0.0 },
        audiomoth_labels: { "2474750264200FAD": "A1", "24FCBD0864934CA8": "A2",
                            "24E1440360AD1F2B": "A3" },
        audiomoth_sync_offsets_ms: {
          "2474750264200FAD": { offset_ms: -6.44, calibrated_at: Date.now() / 1000 - 3 * 86400,
                                sample_rate: 192000, block_size: 32768, tone_hz: 25000, drive: "pwm" },
          "24FCBD0864934CA8": -3.43,
        },
      },
    },
    // An Ephys sync module (plans/ttl-applications-ephys-sync.md): sync line
    // confirmed in Open Ephys (ttlLinesMock.js), experiment-start line not.
    "ttl-ephys-2904": {
      id: "ttl-ephys-2904",
      name: "Ephys sync",
      type: "ttl",
      ip: "10.0.0.42",
      status: "READY",
      online: true,
      ready: true,
      checks: {},
      group: "other",
      version: "v0.6.1-mock",
      // Module version sync: one module the controller couldn't update.
      build_state: "behind",
      build_error: "No space left on device",
      config_sync_status: "SYNCED",
      config: {
        module: { name: "Ephys sync", group: "other" },
        ttl: {
          active_logic: "active_low",
          _active_logic_options: ["active_low", "active_high"],
          _available_pins: [2, 3, 4, 17, 19, 22, 26, 27],
          _available_modes: ["None", "pseudorandom", "experiment_clock", "interval_pulse",
                             "experiment_start", "experiment_marker", "scheduled", "input"],
          _mode_settings_schema: {
            _pseudorandom: {
              _min_interval: { type: "float", min: 0, default: 0.1 },
              _max_interval: { type: "float", min: 0.1, default: 1 },
              _pulse_duration: { type: "float", default: 0.2 },
            },
            _experiment_start: {
              _delay_s: { type: "float", min: 0.001, default: 0.001 },
              _pulse_duration_s: { type: "float", min: 0.001, default: 0.02 },
            },
            _input: { _debounce_ms: { type: "int", min: 0, default: 50 } },
          },
          pins: {
            26: { mode: "pseudorandom", system: "open_ephys", channel: 1,
                  min_interval: 0.1, max_interval: 1, pulse_duration: 0.2 },
            19: { mode: "experiment_start", channel: 2,
                  delay_s: 0.001, pulse_duration_s: 0.02 },
          },
        },
      },
    },
    "ttl-module-7788": {
      id: "ttl-module-7788",
      name: "TTL box",
      type: "ttl",
      ip: "10.0.0.41",
      status: "READY",
      online: true,
      ready: true,
      checks: {},
      group: "other",
      version: "v0.6.1-mock",
      config_sync_status: "SYNCED",
      // Two scheduled pins and an example session protocol, for the TTL
      // card's Protocol tab (plans/session-protocol.md).
      config: {
        module: { name: "TTL box", group: "other" },
        led_strip_status: {
          strips: {
            left: { count: 30, driver: "spi", bus: "spi0", device: "/dev/spidev0.0", data_gpio: 10, claims: [8, 10, 11], order: "GRB", rgbw: false, label: "Left cue light", mock: true },
            right: { count: 30, driver: "pio", bus: null, device: "/dev/leds0", data_gpio: 4, claims: [4], order: "RGBW", rgbw: true, label: "Right cue light", mock: true },
          },
          errors: {},
        },
        ttl: {
          active_logic: "active_low",
          _active_logic_options: ["active_low", "active_high"],
          _available_pins: [2, 3, 4, 17, 19, 22, 26, 27],
          _available_modes: ["None", "pseudorandom", "experiment_clock", "interval_pulse",
                             "experiment_start", "experiment_marker", "scheduled", "input"],
          _mode_settings_schema: {
            _experiment_clock: {
              _duty_cycle: { type: "float", min: 0.1, max: 1.0, default: "0.75" },
              _period: { type: "float", default: 1 },
            },
            _scheduled: {},
            _input: { _debounce_ms: { type: "int", min: 0, default: 50 } },
          },
          pins: {
            2: { mode: "scheduled", label: "Lights" },
            17: { mode: "scheduled", label: "Footshock" },
            3: { mode: "input", debounce_ms: 0, label: "Lever" },
            19: { mode: "experiment_clock", duty_cycle: 0.75, period: 1 },
          },
          // Two LED strips (plans/ttl-led-strip.md), simulated.
          led_strips: {
            left: { bus: "spi0", count: 30, order: "GRB", label: "Left cue light", mock: true },
            right: { driver: "pio", gpio: 4, device: "/dev/leds0", count: 30, rgbw: true, label: "Right cue light", mock: true },
          },
          _led_strip_orders: ["GRB", "RGB", "BRG", "RBG", "GBR", "BGR",
                              "GRBW", "RGBW", "BRGW", "RBGW", "GBRW", "BGRW"],
          protocol: {
            version: 1, name: "habituation then tones", seed: 1234, end_state: "all_inactive",
            steps: [
              { at_s: 0.1, action: "set", params: { pin: 2, level: "high" } },
              { at_s: 180, action: "set", params: { pin: 2, level: "low" } },
              { at_s: 200, action: "train", params: { pin: 17, rate_hz: 2, width_s: 0.2, count: 20 } },
              { at_s: 240, action: "repeat", times: 10, every_s: 20, jitter_s: [0, 10],
                steps: [{ at_s: 0, action: "pulse", params: { pin: 17, width_s: 1.5 } }] },
            ],
          },
        },
        recording: { segment_length_mins: 60 },
      },
    },
    // A sound module with what it reports for protocol checks
    // (sound_hardware: card, outputs, file lengths).
    "sound_9f00": {
      id: "sound_9f00",
      name: "Speaker box",
      type: "sound",
      ip: "10.0.0.42",
      status: "READY",
      online: true,
      ready: true,
      checks: {},
      group: "other",
      version: "v0.6.1-mock",
      config_sync_status: "SYNCED",
      config: {
        module: { name: "Speaker box", group: "other" },
        sound: { volume: 1, duration: 1, output_latency_offset_ms: 0 },
        sound_hardware: {
          present: true, board: "HiFiBerry DAC8x", card_id: "sndrpihifiberry", card_index: 2,
          device: "hw:CARD=sndrpihifiberry,DEV=0", channels: 8, outputs: 4,
          presence_verified: false, channels_from: "alsa",
          detail: "HiFiBerry DAC8x (card 2 'sndrpihifiberry'): 8 channels, 4 stereo outputs",
          files: { "tone_5k.wav": 3.0, "dog_bark.wav": 1.42 },
        },
        recording: { segment_length_mins: 120 },
      },
    },
    // Only in the apa build, which is the only one with a panel for it.
    ...(import.meta.env.VITE_VARIANT === "apa" ? {
      "apa_camera_7c1e": {
        id: "apa_camera_7c1e",
        name: "Arena overhead",
        type: "apa_camera",
        ip: "10.0.0.172",
        status: "READY",
        online: true,
        ready: true,
        checks: {},
        group: "cameras",
        version: "v0.6.1-mock",
        config_sync_status: "SYNCED",
      },
      "apa_arduino_2904": {
        id: "apa_arduino_2904",
        name: "APA rig",
        type: "apa_arduino",
        ip: "10.0.0.190",
        status: "READY",
        online: true,
        ready: true,
        checks: {},
        group: "other",
        version: "v0.6.1-mock",
        config_sync_status: "SYNCED",
      },
    } : {}),
  };
}

// The APA Arduinos as the module reports them (arduino_state); socketMock.js
// steps it and handles the module's commands. Poke it from the console via
// window.__mockSocket.apa / .silenceArduino(ms).
function makeApaRig() {
  return {
    rotating: false, rpm: 0, rpmSetpoint: 2,
    shockActivated: false, holdUntil: 0, pulseOnUntil: 0, nextPulseAt: 0,
    attempted: 0, delivered: 0, maxShocks: 50,
    currentMa: 0.5, timeOnS: 0.5, timeOffS: 1.0,
    silentUntil: 0,
  };
}

// ── Per-module health (ModuleHealthSnapshot-ish) ──────────────────────────
function lightingHealth() {
  // The heartbeat's lighting block, so guests (who can't poll) see it too.
  return {
    cpu_usage: 4.1, cpu_temp: 41.2, memory_usage: 18.0, status: "online",
    ptp: 0.0000011, phc: 0.0000008, ptp4l_offset_ns: 1100, phc2sys_offset_ns: 800,
    recording: false, hardware_fault: null, last_heartbeat: now(),
    version: "v0.6.1-mock", lighting: lightingState(makeLightingModule()),
  };
}

function makeHealth() {
  if (HABITAT) return { [LIGHTING_ID]: lightingHealth(), ...habitatHealth() };
  return {
    [LIGHTING_ID]: lightingHealth(),
    "camera-module-a1b2": {
      cpu_usage: 34.2, cpu_temp: 52.1, memory_usage: 41.0,
      memory_total_gb: 8, disk_space: 38.0, disk_used_gb: 45.0, disk_total_gb: 118.0,
      ptp: 0.0000012, phc: 0.0000009, ptp4l_offset_ns: 1200, phc2sys_offset_ns: 900,
      status: "READY", recording: false, hardware_fault: null,
      throttled: 0, last_heartbeat: now(), rec_bytes_per_s: null,
      audio_clip_pct: null, frame_clip_pct: 0.0, version: "v0.6.1-mock",
    },
    "camera-module-c3d4": {
      cpu_usage: 58.7, cpu_temp: 61.4, memory_usage: 52.0,
      memory_total_gb: 8, disk_space: 71.0, disk_used_gb: 84.0, disk_total_gb: 118.0,
      ptp: 0.0000021, phc: 0.0000015, ptp4l_offset_ns: 2100, phc2sys_offset_ns: 1500,
      status: "RECORDING", recording: true, hardware_fault: null,
      throttled: 0, last_heartbeat: now(), rec_bytes_per_s: 2_600_000,
      audio_clip_pct: null, frame_clip_pct: 1.2, version: "v0.6.1-mock",
    },
    "microphone-module-e5f6": {
      cpu_usage: 12.0, cpu_temp: 44.9, memory_usage: 22.0,
      memory_total_gb: 8, disk_space: 9.0, disk_used_gb: 108.0, disk_total_gb: 118.0,
      ptp: 0.0000008, phc: 0.0000006, ptp4l_offset_ns: 800, phc2sys_offset_ns: 600,
      status: "NOT_READY", recording: false,
      hardware_fault: "No AudioMoth microphones detected",
      throttled: 0x50005, last_heartbeat: now(), rec_bytes_per_s: null,
      audio_clip_pct: null, frame_clip_pct: null, version: "v0.6.1-mock",
    },
  };
}

function makeControllerHealth() {
  return {
    ip: "10.0.0.1", cpu_temp: 49.3, cpu_usage: 22.0, memory_usage: 37.0,
    memory_total_gb: 8, disk_space: 61.0, disk_used_gb: 72.0, disk_total_gb: 118.0,
    uptime: 4260, throttled: 0, ptp_sync: 2100, version: "v0.6.1-mock",
    load_average: [0.6, 0.7, 0.8],
  };
}

// ── Sessions (RecordingSession dataclass, asdict) ─────────────────────────
function makeSessions() {
  // The habitat build starts idle: the generic sessions' cameras aren't in
  // the simulated habitat, so leave out the one still recording.
  if (HABITAT) {
    const { ["arena-run-20260902_101500"]: _active, ...rest } = makeGenericSessions();
    return rest;
  }
  return makeGenericSessions();
}

function makeGenericSessions() {
  return {
    "arena-run-20260902_101500": {
      session_name: "arena-run-20260902_101500",
      target: "cameras",
      state: "active",
      modules: ["camera-module-c3d4"],
      start_time: "2026-09-02T10:15:00Z",
      end_time: null,
      error_message: "",
      error_time: null,
      scheduled: false,
      duration_minutes: 12.25,
      timed_stop_at: now() + 600,
      module_stop_states: { "camera-module-c3d4": "recording" },
      module_export_states: { "camera-module-c3d4": "idle" },
      total_exports_complete: 3, total_exports_failed: 0, pending_exports: 0,
      stopped_epoch: null,
    },
    "habituation-20260901_140000": {
      session_name: "habituation-20260901_140000",
      target: "cameras",
      state: "stopped",
      modules: ["camera-module-a1b2", "camera-module-c3d4"],
      start_time: "2026-09-01T14:00:00Z",
      end_time: "2026-09-01T14:45:00Z",
      error_message: "",
      error_time: null,
      scheduled: false,
      duration_minutes: 45,
      timed_stop_at: null,
      module_stop_states: {},
      module_export_states: {
        "camera-module-a1b2": "complete", "camera-module-c3d4": "complete",
      },
      total_exports_complete: 18, total_exports_failed: 0, pending_exports: 0,
      stopped_epoch: now() - 80000,
    },
    // Just stopped, its modules still copying to the share one at a time
    // (socketMock.js steps the export queue).
    "trial-20261013_161356": {
      session_name: "trial-20261013_161356",
      target: "all",
      state: "stopped",
      modules: ["camera-module-c3d4", "camera-module-a1b2", "microphone-module-e5f6"],
      start_time: "2026-10-13T16:13:56Z",
      end_time: "2026-10-13T16:27:00Z",
      error_message: "",
      error_time: null,
      scheduled: false,
      duration_minutes: 13,
      timed_stop_at: null,
      module_stop_states: {},
      module_export_states: {
        "camera-module-c3d4": "pending", "camera-module-a1b2": "pending",
        "microphone-module-e5f6": "pending",
      },
      total_exports_complete: 0, total_exports_failed: 0, pending_exports: 3,
      stopped_epoch: now() - 30,
    },
  };
}

// Render (compose) history for the Post-Process page and session pages.
function makeComposeJobs() {
  const t = now();
  const spec = (session, extra = {}) => ({
    session_name: session, date_dir: "20261013", streams: ["camera-module-a1b2", "camera-module-c3d4"],
    layout: "auto", fps: 15, fmt: "mp4",
    audio: { mode: "panel", source: null, spectrogram: {}, height_pct: null }, ...extra,
  });
  return {
    j_running: { id: "j_running", spec: spec("trial-20261013_161356"), state: "running",
      progress: 0.42, stage: "compositing video", output_rel: null, error: null, warnings: [],
      created_at: t - 300, started_at: t - 290, finished_at: null, output_bytes: null },
    j_done: { id: "j_done", spec: spec("habituation-20260901_140000", { fps: 30 }), state: "done",
      progress: 1, stage: "done",
      output_rel: "habituation-20260901_140000/20260901/habituation-20260901_140000_composed_j_done.mp4",
      error: null, warnings: [], created_at: t - 86400, started_at: t - 86390,
      finished_at: t - 85800, output_bytes: 734_003_200 },
    j_int: { id: "j_int", spec: spec("habituation-20260901_140000", { audio: { mode: "none" } }),
      state: "interrupted", progress: 0.61, stage: "interrupted", output_rel: null,
      error: "Stopped by a controller restart; use Re-run to render it again", warnings: [],
      created_at: t - 7200, started_at: t - 7190, finished_at: t - 6000, output_bytes: null },
  };
}

// The export queue for the session above: one module copying at a time.
function makeExportSim() {
  const session = "trial-20261013_161356";
  return {
    session,
    order: ["camera-module-c3d4", "camera-module-a1b2", "microphone-module-e5f6"],
    sizes: {
      "camera-module-c3d4": [4, 230_000_000], "camera-module-a1b2": [4, 212_000_000],
      "microphone-module-e5f6": [6, 95_000_000],
    },
    index: 0,
    bytes: 0,
  };
}

// ── Controller config (base_config.json controller side, trimmed) ─────────
function makeControllerConfig() {
  return {
    controller: { name: "Mock Rig", location: "Bench" },
    export: {
      max_concurrent_exports: 1,
      share_ip: "10.0.0.9", share_path: "recordings",
      share_username: "researcher", share_password: "",
    },
    recording: {
      ptp_start_gate_us: 50.0, ptp_threshold_us: 1000.0,
      nas_min_free_pct: 5, nas_warn_free_pct: 15, local_min_free_pct: 10,
      export_stale_mins: 150,
    },
    alerts: { teams_webhook_url: "" },
    rig: rigDefaults(),
    frontend: { theme_id: "default", dark_mode: true, accent_color: "#6495ed", custom_themes: [],
      font_body: "system", font_heading: "", custom_fonts: [] },
  };
}

// ── Storage overview (web.py _storage_overview) ───────────────────────────
function makeStorageOverview() {
  return {
    nas: {
      destination: "//10.0.0.9/recordings", status: "ok",
      checked_at: now() - 40,
      free_gb: 812.4, free_pct: 63, total_gb: 1288.0,
      warn_free_pct: 15, min_free_pct: 5,
    },
    // storage_forecast.fill_forecast: 812.4 GB free at 21.3 GB/day
    fill_forecast: {
      state: "filling", window_days: 7.0, gb_per_day: 21.3,
      days_to_full: 38.1, full_at: now() + 38.1 * 86400,
      days_to_min: 35.1, min_at: now() + 35.1 * 86400,
    },
    exports: {
      pending: 4, failed: 0,
      sessions: [
        // Exporting now (the export queue sim has it) ...
        { session_name: "trial-20261013_161356", state: "stopped", pending: 3, failed: 0, complete: 0 },
        // ... and a count left behind with nothing exporting.
        { session_name: "habituation-20260901_140000", state: "stopped", pending: 1, failed: 0, complete: 18 },
      ],
    },
    disks: [
      {
        module_id: "microphone-module-e5f6", name: "Ceiling mic", type: "microphone",
        used_pct: 91.0, free_gb: 10.0, total_gb: 118.0, recording: false,
        est_mb_per_min: 22.0, measured_mb_per_min: null, est_note: "",
        local_buffer_min: 465,
      },
      {
        module_id: "camera-module-c3d4", name: "Arena", type: "camera",
        used_pct: 71.0, free_gb: 34.0, total_gb: 118.0, recording: true,
        est_mb_per_min: 15.2, measured_mb_per_min: 14.8, est_note: "",
        local_buffer_min: 2350,
      },
      {
        module_id: "camera-module-a1b2", name: "Home", type: "camera",
        used_pct: 38.0, free_gb: 73.0, total_gb: 118.0, recording: false,
        est_mb_per_min: 15.2, measured_mb_per_min: null, est_note: "",
        local_buffer_min: 4900,
      },
    ],
    data_rate: {
      recording_mb_per_min: 14.8, recording_module_count: 1,
      share_runway_hours: 1096.5,
      fleet_est_mb_per_min: 52.4, fleet_est_module_count: 3,
      est_share_runway_hours: 264.7,
    },
  };
}

// Single mutable state object the mock reads/writes so mutations (start
// recording, save config, ...) reflect in the UI. reset() rebuilds it.
export const state = {
  modules: makeModules(),
  health: makeHealth(),
  controllerHealth: makeControllerHealth(),
  sessions: makeSessions(),
  controllerConfig: makeControllerConfig(),
  storageOverview: makeStorageOverview(),
  moduleConfigs: {},
  systemState: { recording: !HABITAT, uptime: 71, ptp_sync: 2100 },
  firstRun: { needed: false },
  apa: makeApaRig(),
  exportSim: makeExportSim(),
  composeJobs: makeComposeJobs(),
};

export function reset() {
  state.modules = makeModules();
  state.health = makeHealth();
  state.controllerHealth = makeControllerHealth();
  state.sessions = makeSessions();
  state.controllerConfig = makeControllerConfig();
  state.storageOverview = makeStorageOverview();
  state.moduleConfigs = {};
  state.systemState = { recording: !HABITAT, uptime: 71, ptp_sync: 2100 };
  state.firstRun = { needed: false };
  state.apa = makeApaRig();
  state.exportSim = makeExportSim();
  state.composeJobs = makeComposeJobs();
}
