import { useEffect, useMemo, useRef, useState } from "react";
import "./ControllerConfigCard.css";
import socket from "/src/socket";
import { confirmIfOtherAdmins } from "/src/clients";
import useIsLoggedIn from "/src/hooks/useIsLoggedIn";
import { useConfigForm } from "../useConfigForm";
import { useHashTab } from "../useHashTab";
import { filterPrivateKeys } from "../configUtils";
import ExportConfigSection from "./ExportConfigSection";
import RfidDbSection from "./RfidDbSection";
import RigProfileSection from "./RigProfileSection";
import ConfigActionBar, { HeaderSaveButton } from "../ConfigActionBar";
import ControllerActionsMenu from "/src/basic/components/ControllerActionsMenu/ControllerActionsMenu";
import ThemeImportModal from "/src/basic/components/ThemeImportModal/ThemeImportModal";
import useLiveThemePreview from "/src/hooks/useLiveThemePreview";
import FontImportModal from "/src/basic/components/FontImportModal/FontImportModal";
import useLiveFontPreview from "/src/hooks/useLiveFontPreview";
import { BUILTIN_FONTS, DEFAULT_FONT_ID, frontendFonts } from "/src/basic/utils/fonts";
import { formatBytes } from "/src/basic/pages/Recording/sessionFormat";
import {
  effectiveFrontend, loadAppearance, onAppearanceChange, saveAppearance, validAppearance,
} from "/src/basic/utils/appearance";
import {
  listThemes, themeTokens, frontendTheme, DEFAULT_THEME_ID, BUILTIN_THEMES,
} from "/src/basic/utils/themes";

const BUILTIN_THEME_IDS = new Set(BUILTIN_THEMES.map(t => t.id));

const TABS = [
  { key: "basic",      label: "Basic"      },
  { key: "thresholds", label: "Thresholds" },
  { key: "export",     label: "Export"     },
  { key: "rfid",       label: "RFID DB"    },
  { key: "rig",        label: "Rig"        },
  { key: "alerts",     label: "Alerts"     },
  { key: "frontend",   label: "Frontend"   },
];

// recording.* keys surfaced on the Thresholds tab. Every one is wired:
//  - ptp_start_gate_us   -> recording-START gate: _check_ptp_sync (recording.py) blocks
//                           a session start until every target module is under this
//  - ptp_threshold_us    -> mid-recording "PTP sync degraded" warning (recording.py)
//  - nas_min_free_pct     -> scheduled-session pre-flight block + mid-recording NAS check
//  - nas_warn_free_pct    -> "NAS space low" warning
//  - local_min_free_pct   -> scheduled-session pre-flight per-module low-disk warning
//  - export_stale_mins    -> "export stalled" alert for a session still exporting
const THRESHOLD_FIELDS = [
  { key: "ptp_start_gate_us",  label: "PTP start gate (µs)", step: 1,
    hint: "A session won't start until every target module's clock offset (both servos) is under this. Kept tight so recording only begins on a converged, stable offset — 50 µs is sub-frame at every fps. Raise it on a multi-hop network if transient jitter causes start retries." },
  { key: "ptp_threshold_us",   label: "PTP degraded warning (µs)", step: 1,
    hint: "Warn (not block) mid-recording if a module's offset exceeds this. Deliberately looser than the start gate so routine sub-ms jitter doesn't alert." },
  { key: "nas_min_free_pct",   label: "NAS minimum free (%)", step: 1,
    hint: "A scheduled session will not start, and a running one alerts, below this much free space on the export share." },
  { key: "nas_warn_free_pct",  label: "NAS warning free (%)", step: 1,
    hint: "Advisory 'NAS space low' alert threshold. Should be above the minimum." },
  { key: "local_min_free_pct", label: "Module local minimum free (%)", step: 1,
    hint: "Per-module SD-card free space below which a scheduled session flags a low-disk warning at start." },
  { key: "export_stale_mins",  label: "Export stall alert (min)", step: 5,
    hint: "Alert if a session still has files waiting to export this long after they were recorded." },
];

// recording.* keys read by the post-session sync-quality check
// (framesync_check.py classify(); defaults in DEFAULT_THRESHOLDS). `scale`
// shows a stored fraction as a percentage (0.001 -> 0.1 %). Applies to
// checks run after saving; Re-check on a session re-runs it.
const FRAMESYNC_FIELDS = [
  { key: "ptp_gate_us", label: "PTP offset: amber at (µs)", step: 1,
    hint: "Session marked amber if any module's clock offset (95th percentile, either servo) reached this. Separate from the start gate above." },
  { key: "ptp_amber_us", label: "PTP offset: red at (µs)", step: 1,
    hint: "Session marked red at or above this offset." },
  { key: "framesync_detrended_p95_green_us", label: "Camera jitter: amber above (µs)", step: 1,
    hint: "Synced cameras only. How far frames wander once the fixed phase offset and drift between two cameras are removed (95th percentile)." },
  { key: "framesync_detrended_p95_amber_us", label: "Camera jitter: red above (µs)", step: 1,
    hint: "Red above this jitter." },
  { key: "framesync_drift_accum_halfframe_frac_amber", label: "Camera drift: amber above (% of half a frame)", step: 5, scale: 100,
    hint: "Synced cameras only. Drift between two cameras built up over the whole recording, as a share of half a frame period (16.7 ms at 30 fps)." },
  { key: "framesync_drift_accum_halfframe_frac_red", label: "Camera drift: red above (% of half a frame)", step: 5, scale: 100,
    hint: "Red above this; at 100 % frames could pair with the wrong partner by the end." },
  { key: "framesync_artefact_frac_amber", label: "Unmatched frames: amber above (%)", step: 0.5, scale: 100,
    hint: "Synced cameras only. Frames with no partner on the other camera within one frame period." },
  { key: "framesync_dropped_frac_amber", label: "Dropped frames: amber above (%)", step: 0.01, scale: 100,
    hint: "Every camera. Dropped frames as a share of that camera's frames." },
  { key: "framesync_dropped_frac_red", label: "Dropped frames: red above (%)", step: 0.1, scale: 100,
    hint: "Red above this share of dropped frames." },
  { key: "framesync_fps_dev_amber", label: "Frame rate off by: amber above (%)", step: 0.5, scale: 100,
    hint: "Every camera. Real frame rate against the configured one." },
  { key: "framesync_rate_cv_amber", label: "Uneven frame timing: amber above (gap CV)", step: 0.01,
    hint: "Every camera. Spread of the time between frames (standard deviation / mean); 0 is perfectly even." },
  { key: "framesync_day_settle_hours", label: "Habitat: check a day after (h past midnight)", step: 1,
    hint: "Habitat sessions are checked one UTC day at a time, this long after midnight, so late files can arrive." },
];

// Display value for a field with an optional `scale` (fraction -> %), rounded
// so 0.001 * 100 shows as 0.1, not 0.09999999999999999.
const scaled = (v, scale) =>
  v == null || v === "" ? "" : scale ? +(v * scale).toPrecision(10) : v;

// "Send test alert" button + ✓/✗ result, one per alert channel.
// `status`: null | "testing" | { success, detail }.
function AlertTestRow({ status, disabled, title, onClick }) {
  return (
    <div className="teams-test-row">
      <button type="button" className="teams-test-btn"
        disabled={status === "testing" || disabled} title={title} onClick={onClick}>
        {status === "testing" ? "Sending…" : "Send test alert"}
      </button>
      {status && status !== "testing" && (
        <span className={`teams-test-result ${status.success ? "teams-test-result--ok" : "teams-test-result--fail"}`}>
          {status.success ? "✓" : "✗"} {status.detail}
        </span>
      )}
    </div>
  );
}

// A hard-to-guess public ntfy.sh topic: anyone who knows a topic name can
// read it. getRandomValues works over plain HTTP (randomUUID doesn't).
function randomNtfyTopicUrl() {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  const hex = Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
  return `https://ntfy.sh/saviour-${hex}`;
}

function ControllerConfigCard() {
  const loggedIn = useIsLoggedIn();
  const { formData, setFormData, handleChange, markSaved, isDirty } = useConfigForm();
  const [controllerInfo, setControllerInfo] = useState({ ip: null, version: null });
  const [saveStatus, setSaveStatus] = useState(null);
  const [activeTab, setActiveTab] = useHashTab("basic", TABS.map(t => t.key));
  const [teamsTestStatus, setTeamsTestStatus] = useState(null); // null | "testing" | {success, detail}
  const [ntfyTestStatus, setNtfyTestStatus] = useState(null);
  // null == closed; "new" == the blank import flow; {copy: theme} == a new
  // theme starting from that one; a theme object == editing that custom theme.
  const [themeModal, setThemeModal] = useState(null);
  const [fontModal, setFontModal] = useState(false);
  // Which appearance the Frontend tab edits: this browser's own choices
  // (stored in this browser, applied at once) or the rig default (config,
  // applied on Save to every browser that hasn't chosen its own).
  const [appearanceScope, setAppearanceScope] = useState("browser");
  const [choices, setChoices] = useState(loadAppearance);
  useEffect(() => onAppearanceChange(setChoices), []);
  const saveTimerRef = useRef(null);

  // The theme tile and dark mode toggle preview on the whole page as soon as
  // they're clicked; Save keeps it, leaving the page unsaved drops it. Matches
  // the configured theme until something is changed, and shows nothing until
  // the config has loaded (an empty form would read as "default, dark").
  // In browser scope the choices apply straight away (useControllerTheme),
  // so there's nothing to preview over the page.
  const rigFe = formData?.frontend;
  const browserScope = appearanceScope === "browser";
  const previewFe = rigFe && !browserScope ? rigFe : null;
  const livePreview = useMemo(() => (previewFe ? frontendTheme(previewFe) : null), [previewFe]);
  useLiveThemePreview(livePreview?.tokens ?? null, livePreview?.darkMode ?? true);
  // Same for the font pickers.
  useLiveFontPreview(previewFe);
  // What the pickers show: this browser's view, or the rig default being edited.
  const shownFe = browserScope ? effectiveFrontend(rigFe, choices) : rigFe;
  const ownChoices = rigFe ? validAppearance(rigFe, choices) : {};
  const hasOwnChoices = Object.keys(ownChoices).length > 0;
  const customFonts = rigFe?.custom_fonts ?? [];
  const previewFonts = frontendFonts(shownFe);

  const setAppearance = (key, value) => {
    if (browserScope) {
      saveAppearance({ ...choices, [key]: value });
    } else {
      setFormData(fd => ({ ...fd, frontend: { ...(fd?.frontend || {}), [key]: value } }));
    }
  };
  const makeRigDefault = () => {
    setFormData(fd => ({ ...fd, frontend: { ...(fd?.frontend || {}), ...ownChoices } }));
    saveAppearance({});
    setAppearanceScope("rig");
  };

  useEffect(() => {
    socket.emit("get_controller_config");
    socket.emit("get_controller_info");

    // Named handlers so cleanup removes exactly these listeners (socket.off(event)
    // with no handler removes *every* listener for that event — since other
    // things also listen on "controller_config_response" (e.g. useControllerTheme,
    // mounted for the lifetime of the app), the bare form would silently kill
    // their listeners too the moment this component unmounts.
    const handleConfigResponse = (data) => {
      setFormData(data.config || {});
      markSaved(data.config || {});
      setSaveStatus(prev => {
        if (prev === "saving") {
          clearTimeout(saveTimerRef.current);
          saveTimerRef.current = setTimeout(() => setSaveStatus(null), 3000);
          return "saved";
        }
        return prev;
      });
    };
    const handleInfoResponse = (data) => {
      setControllerInfo({ ip: data.ip, version: data.version });
    };
    const handleTeamsTestResult = (data) => {
      setTeamsTestStatus(data);
    };
    const handleNtfyTestResult = (data) => {
      setNtfyTestStatus(data);
    };

    socket.on("controller_config_response", handleConfigResponse);
    socket.on("controller_info_response", handleInfoResponse);
    socket.on("teams_test_result", handleTeamsTestResult);
    socket.on("ntfy_test_result", handleNtfyTestResult);

    return () => {
      socket.off("controller_config_response", handleConfigResponse);
      socket.off("controller_info_response", handleInfoResponse);
      socket.off("teams_test_result", handleTeamsTestResult);
      socket.off("ntfy_test_result", handleNtfyTestResult);
      clearTimeout(saveTimerRef.current);
    };
    // Subscribe once on mount; the handlers only call state setters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleSave = () => {
    if (!confirmIfOtherAdmins("Save the controller config")) return;
    setSaveStatus("saving");
    socket.emit("save_controller_config", { config: filterPrivateKeys(formData) });
    markSaved();
  };

  const NOTIFY_TOGGLES = [
    { key: "notify_recording_started", label: "Recording started" },
    { key: "notify_recording_stopped", label: "Recording stopped" },
    { key: "notify_daily_summary",     label: "Daily summary (scheduled sessions)" },
    { key: "notify_session_faults",    label: "Session errors, missed runs & export stalls" },
    { key: "notify_module_offline",    label: "Module goes offline" },
    { key: "notify_module_online",     label: "Module comes back online" },
    { key: "notify_ptp_degraded",      label: "PTP sync degrades mid-recording" },
    { key: "notify_recording_health",  label: "A module self-reports its recording as unhealthy" },
    { key: "notify_disk_space",        label: "Low disk space (local & NAS)" },
    { key: "notify_rig_incomplete",    label: "Required rig hardware missing (Rig tab)" },
  ];

  return (
    <div className="config-card controller-config-card">
      <div className="card-header">
        <div className="card-header-top">
          <h3>Controller Config</h3>
          <div className="card-header-actions">
            <HeaderSaveButton onSave={handleSave} isDirty={isDirty} />
            <ControllerActionsMenu />
          </div>
        </div>
        <div className="device-info">
          {controllerInfo.ip && <span>IP: {controllerInfo.ip}</span>}
          {controllerInfo.version && <span>{controllerInfo.version}</span>}
        </div>
      </div>
      <div className="config-card-body">
        <div className={`config-form${isDirty ? " config-form--dirty" : ""}`}>

          <div className="config-tabs-layout">
          <div className="config-tabs">
            {TABS.map(t => (
              <button key={t.key} type="button"
                className={`config-tab-btn${activeTab === t.key ? " active" : ""}`}
                onClick={() => setActiveTab(t.key)}>
                {t.label}
              </button>
            ))}
          </div>

          <div className="config-tab-content">

            {/* BASIC */}
            {activeTab === "basic" && (
              <>
                <div className="form-field">
                  <label>Name:</label>
                  <input type="text"
                    value={formData?.controller?.name ?? ""}
                    onChange={e => handleChange(["controller", "name"], e)} />
                </div>
                <div className="form-field">
                  <label>Location:</label>
                  <input type="text"
                    placeholder="e.g. Room 204"
                    value={formData?.controller?.location ?? ""}
                    onChange={e => handleChange(["controller", "location"], e)} />
                </div>
                <h4 className="threshold-section-head">Privacy</h4>
                <div className="threshold-field">
                  <label className="teams-notify-row">
                    <input
                      type="checkbox"
                      checked={formData?.privacy?.blank_streams_when_unfocused !== false}
                      onChange={e => handleChange(["privacy", "blank_streams_when_unfocused"], e)}
                    />
                    <span>Black out camera views when the browser window isn&apos;t in use</span>
                  </label>
                  <span className="field-hint">
                    Every camera view goes black as soon as you click into another program,
                    Alt-Tab away or switch tab, and comes back when you click the SAVIOUR
                    window again, so taskbar thumbnails, Alt-Tab and tab previews show
                    black instead of the arena. Turn off for a monitor screen that must
                    stay live while people work in other windows. Clicking the browser&apos;s
                    own minimise button may still leave the last picture in the taskbar
                    thumbnail, and it can&apos;t stop a capture of the page while it&apos;s in use:
                    switch off Visual Search / Lens / Copilot page access by browser policy
                    on viewing machines.
                  </span>
                </div>
              </>
            )}

            {/* THRESHOLDS */}
            {activeTab === "thresholds" && (
              <>
                {THRESHOLD_FIELDS.map(({ key, label, step, hint }) => (
                  <div className="threshold-field" key={key}>
                    <div className="form-field">
                      <label>{label}</label>
                      <input
                        type="number"
                        step={step}
                        value={formData?.recording?.[key] ?? ""}
                        onChange={e => handleChange(["recording", key], e)}
                      />
                    </div>
                    <span className="field-hint">{hint}</span>
                  </div>
                ))}
                <h4 className="threshold-section-head">Session sync-quality check</h4>
                <span className="field-hint">
                  After each session the controller marks it green, amber or red against
                  these limits and writes session_summary.txt and framesync_report.json
                  into the session folder. Changes apply to checks run after saving;
                  use Re-check on a session to apply them to it.
                </span>
                {FRAMESYNC_FIELDS.map(({ key, label, step, hint, scale }) => (
                  <div className="threshold-field" key={key}>
                    <div className="form-field">
                      <label>{label}</label>
                      <input
                        type="number"
                        step={step}
                        min={0}
                        value={scaled(formData?.recording?.[key], scale)}
                        onChange={e => handleChange(["recording", key], {
                          target: {
                            type: "number",
                            value: scale && e.target.value !== ""
                              ? Number(e.target.value) / scale : e.target.value,
                          },
                        })}
                      />
                    </div>
                    <span className="field-hint">{hint}</span>
                  </div>
                ))}
              </>
            )}

            {/* EXPORT */}
            {activeTab === "export" && (
              <ExportConfigSection
                exportConfig={formData?.export}
                handleChange={handleChange}
              />
            )}

            {/* RFID DB (long-term MariaDB for RFID reads) */}
            {activeTab === "rfid" && (
              <RfidDbSection
                rfidDb={formData?.rfid_db}
                handleChange={handleChange}
              />
            )}

            {/* RIG (expected hardware; rig_check.py) */}
            {activeTab === "rig" && (
              <RigProfileSection
                rig={formData?.rig}
                onChange={(rig) => setFormData(fd => ({ ...fd, rig }))}
              />
            )}

            {/* ALERTS (Teams webhook, ntfy, and the shared cooldown + event
                toggles -- those live under teams.* for history but apply to
                both channels; see notify.py) */}
            {activeTab === "alerts" && (
              <>
                <fieldset className="nested-fieldset teams-fieldset">
                  <legend className="nested-fieldset-legend teams-fieldset-legend">
                    Teams webhook
                  </legend>
                  <div className="nested">
                    <div className="form-field">
                      <label>Webhook URL:</label>
                      <input
                        type="text"
                        value={formData?.teams?.webhook_url ?? ""}
                        onChange={e => handleChange(["teams", "webhook_url"], e)}
                      />
                    </div>
                    <AlertTestRow
                      status={teamsTestStatus}
                      disabled={!formData?.teams?.webhook_url?.trim()}
                      title={formData?.teams?.webhook_url?.trim()
                        ? "Sends a real alert to the webhook URL above (the typed value, saved or not)"
                        : "Enter a webhook URL above first"}
                      onClick={() => {
                        setTeamsTestStatus("testing");
                        socket.emit("test_teams_webhook", { webhook_url: formData?.teams?.webhook_url });
                      }}
                    />
                    <span className="field-hint">
                      Posts an alert card to a Power Automate webhook. Needs internet access.
                    </span>
                  </div>
                </fieldset>

                <fieldset className="nested-fieldset teams-fieldset">
                  <legend className="nested-fieldset-legend teams-fieldset-legend">
                    ntfy
                  </legend>
                  <div className="nested">
                    <div className="form-field">
                      <label>Topic URL:</label>
                      <input
                        type="text"
                        placeholder="https://ntfy.sh/your-topic"
                        value={formData?.ntfy?.url ?? ""}
                        onChange={e => handleChange(["ntfy", "url"], e)}
                      />
                    </div>
                    {!formData?.ntfy?.url?.trim() && (
                      <div className="form-field">
                        <label></label>
                        <button
                          type="button"
                          className="teams-test-btn"
                          title="Fills in a random ntfy.sh topic. Subscribe to it in the ntfy app, then Save."
                          onClick={() => handleChange(["ntfy", "url"], { target: { value: randomNtfyTopicUrl(), type: "text" } })}
                        >
                          Suggest a private topic
                        </button>
                      </div>
                    )}
                    <div className="form-field">
                      <label>Access token (optional):</label>
                      <input
                        type="password"
                        autoComplete="off"
                        placeholder="tk_…"
                        value={formData?.ntfy?.token ?? ""}
                        onChange={e => handleChange(["ntfy", "token"], e)}
                      />
                    </div>
                    <AlertTestRow
                      status={ntfyTestStatus}
                      disabled={!formData?.ntfy?.url?.trim()}
                      title={formData?.ntfy?.url?.trim()
                        ? "Sends a real notification to the topic above (the typed values, saved or not)"
                        : "Enter a topic URL above first"}
                      onClick={() => {
                        setNtfyTestStatus("testing");
                        socket.emit("test_ntfy", { url: formData?.ntfy?.url, token: formData?.ntfy?.token ?? "" });
                      }}
                    />
                    <span className="field-hint">
                      Push notifications to the ntfy phone or desktop app: subscribe to the same topic
                      there. Anyone who knows a public ntfy.sh topic name can read it, so use a long
                      random one or a token. A self-hosted server on the lab network works without
                      internet access.
                    </span>
                  </div>
                </fieldset>

                <fieldset className="nested-fieldset teams-fieldset">
                  <legend className="nested-fieldset-legend teams-fieldset-legend">
                    Alerts (both channels)
                  </legend>
                  <div className="nested">
                    <div className="form-field">
                      <label>Alert cooldown (secs):</label>
                      <input
                        type="number"
                        value={formData?.teams?.alert_cooldown_secs ?? 600}
                        onChange={e => handleChange(["teams", "alert_cooldown_secs"], e)}
                      />
                    </div>
                    <div className="teams-notify-section">
                      <span className="teams-notify-label">Notify on:</span>
                      <div className="teams-notify-grid">
                        {NOTIFY_TOGGLES.map(({ key, label }) => (
                          <label key={key} className="teams-notify-row">
                            <input
                              type="checkbox"
                              checked={formData?.teams?.[key] ?? false}
                              onChange={e => handleChange(["teams", key], e)}
                            />
                            <span>{label}</span>
                          </label>
                        ))}
                      </div>
                    </div>
                    <span className="field-hint">
                      Test alerts bypass the cooldown and these filters.
                    </span>
                  </div>
                </fieldset>
              </>
            )}

            {/* FRONTEND */}
            {activeTab === "frontend" && (
              <>
                <div className="form-field appearance-scope-field">
                  <label>Appearance for:</label>
                  <div className="appearance-scope" role="radiogroup" aria-label="Appearance for">
                    {[
                      { key: "browser", label: "This browser" },
                      { key: "rig", label: "Rig default" },
                    ].map(o => (
                      <button
                        key={o.key}
                        type="button"
                        role="radio"
                        aria-checked={appearanceScope === o.key}
                        className={`appearance-scope-btn${appearanceScope === o.key ? " selected" : ""}`}
                        onClick={() => setAppearanceScope(o.key)}
                      >
                        {o.label}
                      </button>
                    ))}
                  </div>
                  {browserScope ? (
                    <div className="appearance-scope-note">
                      <span className="frontend-accent-hint">
                        {hasOwnChoices
                          ? "This browser has its own appearance. Changes here apply at once and only here; anything not changed follows the rig default."
                          : "This browser follows the rig default. Changes here apply at once and only to this browser."}
                        {" "}Themes and fonts themselves are kept on the controller.
                      </span>
                      <div className="theme-picker-actions">
                        <button
                          type="button"
                          className="teams-test-btn"
                          disabled={!hasOwnChoices}
                          onClick={() => saveAppearance({})}
                        >
                          Use rig default
                        </button>
                        {loggedIn && (
                          <button
                            type="button"
                            className="teams-test-btn"
                            disabled={!hasOwnChoices}
                            title="Copy this browser's appearance into the rig default; Save to apply it"
                            onClick={makeRigDefault}
                          >
                            Make this the rig default
                          </button>
                        )}
                      </div>
                    </div>
                  ) : (
                    <span className="frontend-accent-hint">
                      Shown by every browser that hasn&apos;t chosen its own appearance. Changes
                      preview on this page; Save applies them (leave without saving to go back).
                    </span>
                  )}
                </div>
                <div className="form-field frontend-theme-field">
                  <label>Theme:</label>
                  <div className="theme-picker">
                    {listThemes(rigFe?.custom_themes).map(t => {
                      const darkMode = shownFe?.dark_mode ?? true;
                      const selected =
                        (shownFe?.theme_id ?? DEFAULT_THEME_ID) === t.id;
                      const preview = themeTokens(t, darkMode);
                      return (
                        <label
                          key={t.id}
                          className={`theme-swatch${selected ? " selected" : ""}`}
                          title={t.name}
                        >
                          <input
                            type="radio"
                            name="frontend-theme"
                            value={t.id}
                            checked={selected}
                            onChange={() => setAppearance("theme_id", t.id)}
                          />
                          <span
                            className="theme-swatch-preview"
                            style={{
                              background: preview["--bg-color"],
                              borderColor: preview["--border-color"],
                            }}
                          >
                            <span className="theme-swatch-dot" style={{ background: preview["--card-bg-color"] }} />
                            <span className="theme-swatch-dot" style={{ background: preview["--accent-color"] }} />
                            <span className="theme-swatch-dot" style={{ background: preview["--accent-color-alt"] }} />
                            <span className="theme-swatch-dot" style={{ background: preview["--text-color"] }} />
                          </span>
                          <span className="theme-swatch-name">{t.name}</span>
                          {loggedIn && (
                            <button
                              type="button"
                              className="theme-swatch-copy"
                              title={`Copy "${t.name}" into a new theme`}
                              onClick={e => {
                                e.preventDefault();
                                setThemeModal({ copy: t });
                              }}
                            >
                              ⧉
                            </button>
                          )}
                          {!BUILTIN_THEME_IDS.has(t.id) && loggedIn && (
                            <>
                              <button
                                type="button"
                                className="theme-swatch-edit"
                                title={`Edit "${t.name}"`}
                                onClick={e => {
                                  e.preventDefault();
                                  setThemeModal(t);
                                }}
                              >
                                ✎
                              </button>
                              <button
                                type="button"
                                className="theme-swatch-delete"
                                title={`Delete "${t.name}"`}
                                onClick={e => {
                                  e.preventDefault();
                                  if (window.confirm(`Delete the "${t.name}" theme?`)) {
                                    socket.emit("delete_custom_theme", { id: t.id });
                                  }
                                }}
                              >
                                ×
                              </button>
                            </>
                          )}
                        </label>
                      );
                    })}
                  </div>
                  <div className="theme-picker-actions">
                    <button
                      type="button"
                      className="teams-test-btn"
                      onClick={() => setThemeModal("new")}
                      disabled={!loggedIn}
                      title={loggedIn ? undefined : "Login required for this action"}
                    >
                      + New theme
                    </button>
                  </div>
                  <span className="frontend-accent-hint">
                    Applies across every dashboard variant. Tiles show each theme&apos;s{" "}
                    {(shownFe?.dark_mode ?? true) ? "dark" : "light"} variant.
                  </span>
                </div>
                <div className="form-field">
                  <label>Dark mode:</label>
                  <label className="toggle-switch">
                    <input
                      type="checkbox"
                      checked={shownFe?.dark_mode ?? true}
                      onChange={e => setAppearance("dark_mode", e.target.checked)}
                    />
                    <span className="toggle-switch-track">
                      <span className="toggle-switch-thumb" />
                    </span>
                  </label>
                  <span className="frontend-accent-hint">
                    Each theme has its own light and dark variant.
                  </span>
                </div>
                <div className="form-field frontend-font-field">
                  <label>Fonts:</label>
                  <div className="font-picker">
                    <div className="font-picker-selects">
                      {[
                        { key: "font_body", label: "Body text", same: false },
                        { key: "font_heading", label: "Headings", same: true },
                      ].map(({ key, label, same }) => (
                        <label key={key} className="font-picker-select" htmlFor={`frontend-${key}`}>
                          <span>{label}</span>
                          <select
                            id={`frontend-${key}`}
                            value={shownFe?.[key] ?? (same ? "" : DEFAULT_FONT_ID)}
                            onChange={e => setAppearance(key, e.target.value)}
                          >
                            {same && <option value="">Same as body text</option>}
                            <optgroup label="On each device">
                              {BUILTIN_FONTS.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
                            </optgroup>
                            {customFonts.length > 0 && (
                              <optgroup label="Added fonts">
                                {customFonts.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
                              </optgroup>
                            )}
                          </select>
                        </label>
                      ))}
                    </div>
                    <div className="font-sample">
                      <span className="font-sample-head" style={{ fontFamily: previewFonts.heading }}>
                        Recording sessions
                      </span>
                      <span style={{ fontFamily: previewFonts.body }}>
                        Session 1TS-1627 · camera_d074 · 30 fps · PTP offset 12 µs
                      </span>
                    </div>
                    {customFonts.length > 0 && (
                      <ul className="font-list">
                        {customFonts.map(f => (
                          <li key={f.id}>
                            <span className="font-list-name" style={{ fontFamily: `"${f.name}", sans-serif` }}>{f.name}</span>
                            <span className="font-list-meta">
                              {f.faces.length} file{f.faces.length === 1 ? "" : "s"}, {formatBytes(f.bytes)}
                              {f.source?.kind === "google" ? " · Google Fonts" : " · uploaded files"}
                            </span>
                            {loggedIn && (
                              <button
                                type="button"
                                className="font-list-delete"
                                title={`Delete "${f.name}"`}
                                onClick={() => {
                                  if (window.confirm(`Delete the "${f.name}" font? Anywhere it's used falls back to System.`)) {
                                    socket.emit("delete_custom_font", { id: f.id });
                                  }
                                }}
                              >
                                ×
                              </button>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                    <div className="theme-picker-actions">
                      <button
                        type="button"
                        className="teams-test-btn"
                        onClick={() => setFontModal(true)}
                        disabled={!loggedIn}
                        title={loggedIn ? undefined : "Login required for this action"}
                      >
                        + Add font
                      </button>
                    </div>
                  </div>
                  <span className="frontend-accent-hint">
                    &quot;On each device&quot; fonts use what each computer has
                    installed, so they can differ between computers. Added fonts are stored
                    on the controller and look the same everywhere, with no internet needed.
                  </span>
                </div>
              </>
            )}
          </div>
          </div>

          <div className="config-form-actions">
            <div className="config-section-divider" />

            <ConfigActionBar
              onSave={handleSave}
              isDirty={isDirty}
              saveStatus={saveStatus ?? "idle"}
            />
          </div>
        </div>
      </div>

      {fontModal && (
        <FontImportModal
          existingFonts={customFonts}
          onClose={() => setFontModal(false)}
          onSaved={font => {
            if (!font) return;
            // Pick the new font for body text so the operator sees it straight
            // away: in this browser at once, or previewed in the rig default
            // until Save.
            setAppearance("font_body", font.id);
          }}
        />
      )}

      {themeModal && (
        <ThemeImportModal
          key={themeModal === "new" ? "new"
            : themeModal.copy ? `copy-${themeModal.copy.id}` : themeModal.id}
          editingTheme={themeModal === "new" || themeModal.copy ? null : themeModal}
          copyFrom={themeModal.copy || null}
          onClose={() => setThemeModal(null)}
        />
      )}
    </div>
  );
}

export default ControllerConfigCard;
