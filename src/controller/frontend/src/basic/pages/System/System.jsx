import { useMemo, useEffect, useState } from "react";
import { buildBadge } from "/src/basic/utils/buildState";
import useHealth from "/src/hooks/useHealth";
import useModules from "/src/hooks/useModules";
import socket from "/src/socket";
import { confirmIfOtherAdmins, CONTROLLER_ACTIONS } from "/src/clients";
import ClockModal from "../../components/ClockModal/ClockModal";
import ModuleActionsMenu from "../../components/ModuleActionsMenu/ModuleActionsMenu";
import UpdateProgressModal from "../../components/UpdateProgressModal/UpdateProgressModal";
import useIsLoggedIn from "/src/hooks/useIsLoggedIn";
import { triggerDownload } from "../Recording/sessionFormat";
import usePersistedState from "/src/hooks/usePersistedState";
import SyncPanel from "./SyncPanel";
import NetworkPanel from "./NetworkPanel";
import useRigCheck from "/src/hooks/useRigCheck";
import { RigCheckSummary } from "../../components/RigCheck/RigCheckList";
import "./System.css";
import { moduleKindLabel } from "/src/basic/utils/ttlApplications";
import { piInstance } from "/src/basic/utils/piInstances";
import { cameraPort } from "/src/basic/utils/streamUrls";
import QuickSetupButton from "/src/basic/components/QuickSetup/QuickSetupButton";
import { formatUtc } from "/src/basic/utils/time";

const TABS = [
  ["system", "Devices"],
  ["sync", "Sync"],
  ["network", "Network"],
];

// ── Helpers ───────────────────────────────────────────────────────────────────

function timeAgo(ts) {
  if (!ts) return "-";
  const secs = Math.floor(Date.now() / 1000 - ts);
  if (secs < 5)   return "just now";
  if (secs < 60)  return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  return `${Math.floor(secs / 3600)}h ago`;
}


// Pi `vcgencmd get_throttled` bitmask -> short flag lists (mirror of
// src/shared/health.py decode_throttled; kept inline to avoid a shared JS dep).
function decodeThrottled(v) {
  if (!v) return { now: [], sinceBoot: [] };
  const bits = { 0: "under-voltage", 1: "freq-capped", 2: "throttled", 3: "soft-temp-limit" };
  const now = [], sinceBoot = [];
  for (const b of [0, 1, 2, 3]) {
    if (v & (1 << b)) now.push(bits[b]);
    if (v & (1 << (b + 16))) sinceBoot.push(bits[b]);
  }
  return { now, sinceBoot };
}

// Supervised background threads crash-looping (>= 3 restarts in the last
// hour) -- mirror of src/shared/supervised.py crash_looping().
function restartingBadge(threads) {
  const looping = Object.entries(threads || {})
    .filter(([, t]) => (t?.restarts_last_hour ?? 0) >= 3);
  if (!looping.length) return null;
  const detail = looping
    .map(([name, t]) => `${name}: ${t.restarts_last_hour} restarts in the last hour (${t.last_error})`)
    .join("\n");
  return (
    <span className="val--danger" style={{ marginLeft: 6, fontWeight: 600 }}
      title={`Background thread restarting repeatedly:\n${detail}`}>
      RESTARTING
    </span>
  );
}

function tempCell(t, throttled) {
  const { now, sinceBoot } = decodeThrottled(throttled);
  const marker = now.length ? (
    <span className="val--danger" title={`Throttling now: ${now.join(", ")}`}> ⚡</span>
  ) : sinceBoot.length ? (
    <span className="val--warn" title={`Occurred since boot: ${sinceBoot.join(", ")}`}> ⚡</span>
  ) : null;
  if (t == null) {
    return marker ? <span>-{marker}</span> : <span className="cell--muted">-</span>;
  }
  const cls = now.length || t >= 75 ? "val--danger" : t >= 60 ? "val--warn" : "val--ok";
  return <span className={cls}>{t.toFixed(1)}°C{marker}</span>;
}


function cpuCell(pct) {
  if (pct == null) return <span className="cell--muted">-</span>;
  const cls = pct >= 80 ? "val--danger" : pct >= 60 ? "val--warn" : "";
  return <span className={cls}>{pct.toFixed(1)}%</span>;
}

function memoryCell(usagePct, totalGb) {
  if (usagePct == null) return <span className="cell--muted">-</span>;
  const cls = usagePct >= 85 ? "val--danger" : usagePct >= 70 ? "val--warn" : "";
  if (totalGb != null) {
    const usedGb = (totalGb * usagePct / 100).toFixed(1);
    return <span className={cls || undefined}>{`${usedGb} / ${totalGb.toFixed(1)} GB`}</span>;
  }
  return <span className={cls || undefined}>{`${usagePct.toFixed(1)}%`}</span>;
}

function diskCell(usedPct, usedGb, totalGb) {
  if (usedPct == null && usedGb == null) return <span className="cell--muted">-</span>;
  const cls = (usedPct ?? 0) >= 90 ? "val--danger" : (usedPct ?? 0) >= 75 ? "val--warn" : "";
  if (usedGb != null && totalGb != null) {
    return <span className={cls || undefined}>{`${usedGb.toFixed(1)} / ${totalGb.toFixed(1)} GB`}</span>;
  }
  return <span className={cls || undefined}>{`${(usedPct ?? 0).toFixed(1)}%`}</span>;
}

function ptpVal(ns) {
  if (ns == null) return <span className="cell--muted">-</span>;
  const abs = Math.abs(ns);
  const cls = abs >= 10000 ? "val--danger" : abs >= 1000 ? "val--warn" : "val--ok";
  const display = abs >= 1000
    ? `${(ns / 1000).toFixed(1)} µs`
    : `${Math.round(ns)} ns`;
  return <span className={cls}>{display}</span>;
}

function ptpPairCell(ptp4l_ns, phc2sys_ns) {
  return (
    <div className="ptp-pair">
      <div className="ptp-pair__row">
        <span className="ptp-pair__label">ptp4l</span>
        {ptpVal(ptp4l_ns)}
      </div>
      <div className="ptp-pair__row">
        <span className="ptp-pair__label">phc2sys</span>
        {ptpVal(phc2sys_ns)}
      </div>
    </div>
  );
}

function connectionCell(status) {
  const cls = status === "online"    ? "status-dot--online"
            : status === "suspected" ? "status-dot--suspected"
            : "status-dot--offline";
  return (
    <span className="status-dot-wrapper" title={status}>
      <span className={`status-dot ${cls}`} />
      {status}
    </span>
  );
}

function activityCell(status) {
  if (!status) return <span className="cell--muted">-</span>;
  const cls = status === "RECORDING" ? "activity-badge--recording"
            : status === "READY"     ? "activity-badge--ready"
            : status === "NOT_READY" ? "activity-badge--warn"
            : status === "FAULT"     ? "activity-badge--fault"
            : "activity-badge--idle";
  return <span className={`activity-badge ${cls}`}>{status}</span>;
}

// ── Component ─────────────────────────────────────────────────────────────────

export default function System() {
  const [tab, setTab] = usePersistedState("system.tab", "system");
  const loggedIn = useIsLoggedIn();
  const { moduleHealth, controllerHealth, refresh } = useHealth();
  const { modules, moduleList } = useModules();
  const rig = useRigCheck();

  // Auto-refresh every 30 seconds
  useEffect(() => {
    const id = setInterval(refresh, 30000);
    return () => clearInterval(id);
  }, [refresh]);

  // Build rows grouped by group (defaults to type), then sorted by name within
  // each group. Modules sharing one Pi (a dual_camera Pi's per-camera
  // modules) become one Pi item: the Pi row, then a row per camera.
  const groupedModuleRows = useMemo(() => {
    const rows = Object.entries(modules)
      .map(([id, m]) => ({
        id,
        name: m.name ?? id,
        group: m.group || m.type || id,
        ...moduleHealth[id],
      }));

    const pis = new Map();
    for (const row of rows) {
      const inst = piInstance(row.id);
      if (!inst) continue;
      if (!pis.has(inst.pi)) pis.set(inst.pi, []);
      pis.get(inst.pi).push({ ...row, index: inst.index });
    }
    const items = [];
    for (const row of rows) {
      const inst = piInstance(row.id);
      if (!inst) { items.push({ kind: "module", key: row.id, group: row.group, name: row.name, row }); continue; }
      const members = pis.get(inst.pi);
      if (!members) continue;                 // already added
      pis.delete(inst.pi);
      members.sort((a, b) => a.index - b.index);
      // Pi-wide figures and actions come from camera 0 while it's online
      // (it handles PTP, updates, mend, type changes), else any online camera.
      const primary = members.find(r => modules[r.id]?.online) ?? members[0];
      const lead = members.find(r => r.index === 0) ?? members[0];
      const target = modules[lead.id]?.online ? lead : primary;
      items.push({ kind: "pi", key: inst.pi, group: lead.group, name: inst.pi, members, primary, target });
    }
    items.sort((a, b) => a.group.localeCompare(b.group) || a.name.localeCompare(b.name));

    // Build [{group, items:[]}] structure
    const groups = [];
    for (const item of items) {
      if (!groups.length || groups[groups.length - 1].group !== item.group) {
        groups.push({ group: item.group, items: [] });
      }
      groups[groups.length - 1].items.push(item);
    }
    return groups;
  }, [moduleHealth, modules]);

  // ── Remove module ─────────────────────────────────────────────────────────
  // ── Bug report ────────────────────────────────────────────────────────────
  const [bugReportState, setBugReportState] = useState(null); // null | "collecting" | "ready"
  const [ptpHistoryHours, setPtpHistoryHours] = useState("24");
  const [showDiagnosticsModal, setShowDiagnosticsModal] = useState(false);

  useEffect(() => {
    const onStatus = ({ status }) => {
      if (status === "collecting") setBugReportState("collecting");
    };
    const onReady = ({ token, filename }) => {
      setBugReportState(null);
      const a = document.createElement("a");
      a.href = `/api/bug_report/${token}`;
      a.download = filename;
      a.click();
    };
    socket.on("bug_report_status", onStatus);
    socket.on("bug_report_ready", onReady);
    return () => {
      socket.off("bug_report_status", onStatus);
      socket.off("bug_report_ready", onReady);
    };
  }, []);

  const handleBugReport = () => {
    setBugReportState("collecting");
    setShowDiagnosticsModal(false);
    socket.emit("get_bug_report");
  };

  const handleDownloadPtpHistory = () => {
    const hours = parseFloat(ptpHistoryHours);
    const url = hours > 0
      ? `/api/ptp_history.csv?hours=${hours}`
      : "/api/ptp_history.csv?hours=all";
    triggerDownload(url, `ptp_history_${hours > 0 ? hours : "all"}h.csv`);
    setShowDiagnosticsModal(false);
  };

  // ── Controller actions ────────────────────────────────────────────────────
  // Pis (dual_camera) whose camera rows are shown; collapsed by default,
  // remembered in this browser.
  const [expandedPis, setExpandedPis] = useState(() => {
    try { return new Set(JSON.parse(localStorage.getItem("system.expandedPis") ?? "[]")); }
    catch { return new Set(); }
  });
  const togglePi = (key) => setExpandedPis((prev) => {
    const next = new Set(prev);
    if (next.has(key)) next.delete(key); else next.add(key);
    try { localStorage.setItem("system.expandedPis", JSON.stringify([...next])); } catch { /* private mode */ }
    return next;
  });
  const [showControllerActions, setShowControllerActions] = useState(false);
  const [controllerActionTarget, setControllerActionTarget] = useState(null); // "restart_service" | "reboot" | "shutdown"

  const handleControllerActionConfirm = () => {
    if (!controllerActionTarget) return;
    if (!confirmIfOtherAdmins(CONTROLLER_ACTIONS[controllerActionTarget] ?? "Continue")) return;
    if (controllerActionTarget === "restart_service") {
      socket.emit("restart_saviour_controller_service");
      setDeviceStatuses({ controller: "restarting" });
    } else if (controllerActionTarget === "mend") {
      socket.emit("run_controller_mend");
    } else if (controllerActionTarget === "reboot") {
      socket.emit("reboot_controller");
    } else if (controllerActionTarget === "shutdown") {
      socket.emit("shutdown_controller");
    } else if (controllerActionTarget === "revert") {
      setDeviceStatuses(prev => ({ ...prev, controller: "updating" }));
      socket.emit("revert_controller_update");
    }
    setControllerActionTarget(null);
  };

  // run_controller_mend's answer: started, or why not (session active, already running)
  useEffect(() => {
    const onMend = (d) => {
      if (d?.ok) setDeviceStatuses(prev => ({ ...prev, controller: "restarting" }));
      window.alert(d?.message ?? (d?.ok ? "Mend started" : "Mend failed"));
    };
    socket.on("controller_mend_status", onMend);
    return () => socket.off("controller_mend_status", onMend);
  }, []);

  // ── Set controller time ───────────────────────────────────────────────────
  const [showClockModal, setShowClockModal] = useState(false);

  // Anchor controller time when health arrives, then tick every second so the
  // displayed time and drift stay live between 30 s health polls.
  const [clockRef, setClockRef] = useState(null);
  useEffect(() => {
    if (controllerHealth?.controller_time) {
      setClockRef({
        controllerMs: new Date(controllerHealth.controller_time).getTime(),
        browserMs: Date.now(),
      });
    }
  }, [controllerHealth?.controller_time]);

  const [, setTick] = useState(0);
  useEffect(() => {
    const t = setInterval(() => setTick(n => n + 1), 1000);
    return () => clearInterval(t);
  }, []);

  const displayedControllerMs = clockRef
    ? clockRef.controllerMs + (Date.now() - clockRef.browserMs)
    : null;
  const controllerDriftMs = clockRef ? clockRef.controllerMs - clockRef.browserMs : null;

  // ── Update all devices (ZIP-based deploy) ────────────────────────────────
  const [stagedMeta, setStagedMeta] = useState(null); // { version, size, filename } or null
  const [deviceStatuses, setDeviceStatuses] = useState({}); // id → "updating" | "restarting" | { success, output }
  // Per-module detail while a module update is in flight (module_update_progress):
  // id → { stage, pct, bytes, total, output, startedAt, restartAt }
  const [updateProgress, setUpdateProgress] = useState({});
  const noteProgress = (id, patch) =>
    setUpdateProgress(prev => ({ ...prev, [id]: { ...prev[id], ...patch } }));
  // Pre-update controller snapshots available to revert to, newest first.
  const [controllerBackups, setControllerBackups] = useState([]);

  useEffect(() => {
    socket.emit("get_update_info");
    socket.emit("get_controller_backups");
    const onUpdateInfo = (data) => {
      setStagedMeta(data?.staged ?? null);
    };
    const onBackups = (data) => setControllerBackups(data?.backups ?? []);
    socket.on("update_info", onUpdateInfo);
    socket.on("controller_backups", onBackups);
    return () => {
      socket.off("update_info", onUpdateInfo);
      socket.off("controller_backups", onBackups);
    };
  }, []);

  useEffect(() => {
    const onModuleResult = (data) => {
      if (data.success) {
        // Applied, but not done: the module restarts onto the new code.
        // "Updated" once its health shows a fresh uptime (effect below).
        noteProgress(data.module_id, { stage: "restarting", restartAt: Date.now(), output: data.output });
        setDeviceStatuses(prev => ({ ...prev, [data.module_id]: "restarting" }));
      } else {
        setDeviceStatuses(prev => ({ ...prev, [data.module_id]: { success: false, output: data.output } }));
      }
    };
    const onModuleProgress = (data) => {
      const { module_id: id, ...rest } = data;
      if (rest.stage === "sibling") {
        // Camera 1+ of a dual_camera Pi: camera 0 applies it and restarts both.
        noteProgress(id, { ...rest, restartAt: Date.now() });
        setDeviceStatuses(prev => ({ ...prev, [id]: "restarting" }));
        return;
      }
      noteProgress(id, rest);
      setDeviceStatuses(prev => (prev[id] === undefined ? { ...prev, [id]: "updating" } : prev));
    };
    const onDeployStatus = (data) => {
      if (data.stage === "modules_refused") {
        window.alert(data.message ?? "Modules not updated: a session is recording.");
        return;
      }
      if (data.stage === "modules_notified") {
        // The update modal's "Deploy to modules" targets modules only — the
        // controller is updated by its own step ("Update controller"), so it
        // is not swept into this broadcast and gets no row here.
        setDeviceStatuses(prev => {
          const next = { ...prev };
          moduleList.forEach(m => { if (!next[m.id]) next[m.id] = "updating"; });
          return next;
        });
        const now = Date.now();
        setUpdateProgress(prev => {
          const next = { ...prev };
          moduleList.forEach(m => { next[m.id] = { stage: "sent", startedAt: now }; });
          return next;
        });
      }
    };
    const onDeployError = (data) => {
      setDeviceStatuses(prev => ({ ...prev, controller: { success: false, output: data.error } }));
    };
    const onAuthRequired = () => {
      // A gated action (e.g. "Update") was rejected because the session's
      // login lapsed server-side even though the client still shows
      // logged-in (AuthGate reopens the login form for this). Without this,
      // any row left in the transient "updating"/"restarting" state here
      // would spin forever, since only deploy_update_error used to clear it.
      setDeviceStatuses(prev => {
        const next = { ...prev };
        for (const id of Object.keys(next)) {
          if (next[id] === "updating" || next[id] === "restarting") {
            next[id] = { success: false, output: "Login required — please log in and retry" };
          }
        }
        return next;
      });
    };
    const onReconnect = () => {
      setDeviceStatuses(prev => {
        if (prev.controller === "restarting" || prev.controller === "updating") {
          return { ...prev, controller: { success: true, output: "Service restarted" } };
        }
        return prev;
      });
      socket.emit("get_update_info");
      socket.emit("get_controller_backups");
    };
    socket.on("module_update_result", onModuleResult);
    socket.on("module_update_progress", onModuleProgress);
    socket.on("deploy_update_status", onDeployStatus);
    socket.on("deploy_update_error", onDeployError);
    socket.on("auth_required", onAuthRequired);
    socket.on("connect", onReconnect);
    return () => {
      socket.off("module_update_result", onModuleResult);
      socket.off("module_update_progress", onModuleProgress);
      socket.off("deploy_update_status", onDeployStatus);
      socket.off("deploy_update_error", onDeployError);
      socket.off("auth_required", onAuthRequired);
      socket.off("connect", onReconnect);
    };
  }, [moduleList]);

  // A restarting module is updated once it heartbeats with an uptime shorter
  // than the time since it said it was restarting. Health is polled faster
  // while any module is restarting.
  const anyRestarting = Object.entries(deviceStatuses)
    .some(([id, st]) => id !== "controller" && st === "restarting");
  useEffect(() => {
    if (!anyRestarting) return undefined;
    const t = setInterval(refresh, 4000);
    return () => clearInterval(t);
  }, [anyRestarting, refresh]);
  useEffect(() => {
    const done = {};
    for (const [id, st] of Object.entries(deviceStatuses)) {
      if (id === "controller" || st !== "restarting") continue;
      const at = updateProgress[id]?.restartAt;
      const h = moduleHealth[id];
      if (!at || !h?.uptime || !h?.last_heartbeat) continue;
      const sinceRestart = (h.last_heartbeat * 1000 - at) / 1000;
      if (sinceRestart > 0 && h.uptime < sinceRestart + 5) {
        done[id] = { success: true,
          output: `Restarted on ${modules[id]?.version ?? h.version ?? "the new version"}` };
      }
    }
    if (Object.keys(done).length) setDeviceStatuses(prev => ({ ...prev, ...done }));
  }, [moduleHealth, deviceStatuses, updateProgress, modules]);

  const updateDevices = useMemo(() => {
    if (Object.keys(deviceStatuses).length === 0) return [];
    const rows = [];
    if (deviceStatuses.controller !== undefined) rows.push({ id: "controller", name: "Controller" });
    moduleList.forEach(m => { if (deviceStatuses[m.id] !== undefined) rows.push({ id: m.id, name: m.name }); });
    return rows;
  }, [deviceStatuses, moduleList]);

  // Surface update progress as a modal that follows on from whatever
  // triggered it (Deploy to All Modules, Update/Revert on the controller,
  // …) rather than a table quietly appearing at the bottom of the page.
  // Opens itself the moment there's something to show; closing it doesn't
  // clear deviceStatuses, so reopening (re-triggering an update) still
  // shows the latest state.
  const [showUpdateProgress, setShowUpdateProgress] = useState(false);
  useEffect(() => {
    if (updateDevices.length > 0) setShowUpdateProgress(true);
  }, [updateDevices.length]);

  // ── Mend all modules ──────────────────────────────────────────────────────
  // Broadcasts via send_command's module_id: "all", which only ever reaches
  // self.facade.get_modules() on the backend -- the controller is a
  // structurally separate object there and can never be swept into this,
  // same guarantee the existing Refresh button already relies on.
  const [mendAllTarget, setMendAllTarget] = useState(false);
  const [mendAllStatus, setMendAllStatus] = useState(null); // null | "sent"

  // Reboot every module (not the controller). Moved here from the old
  // ModuleList bulk buttons; Update All is the Version column's Update panel.
  const [rebootAllTarget, setRebootAllTarget] = useState(false);
  const [rebootAllStatus, setRebootAllStatus] = useState(null); // null | "sent"
  const recordingCount = moduleList.filter((m) => m.status === "RECORDING").length;

  const handleRebootAllConfirm = () => {
    socket.emit("send_command", { module_id: "all", type: "reboot", params: {} });
    setRebootAllTarget(false);
    setRebootAllStatus("sent");
    setTimeout(() => setRebootAllStatus(null), 5000);
  };

  const handleMendAllConfirm = () => {
    socket.emit("send_command", { module_id: "all", type: "run_mend", params: {} });
    setMendAllTarget(false);
    setMendAllStatus("sent");
    setTimeout(() => setMendAllStatus(null), 5000);
  };

  const dash = <span className="cell--muted">-</span>;

  // One module's row. With `pi`, it's one camera on a shared Pi: the Pi-wide
  // columns (IP, version, CPU, temp, memory, disk, time sync) are on the Pi
  // row above, so this row shows the camera's own preview port instead of
  // the IP, and its version only when it differs from the Pi's.
  const moduleRow = (row, pi = null) => {
    const isOnline = modules[row.id]?.online ?? false;
    const connStatus = isOnline ? (row.status ?? "online") : "offline";
    const moduleStatus = modules[row.id]?.status ?? null;
    const version = modules[row.id]?.version ?? "-";
    const piVersion = pi ? modules[pi.primary.id]?.version : null;
    const classes = [!isOnline && "system-table__offline-row", pi && "system-table__pi-member-row"]
      .filter(Boolean).join(" ");
    return (
      <tr key={row.id} className={classes}>
        <td>
          <span className="device-name">{row.name}</span>
          {pi && <span className="cell--muted" style={{ marginLeft: 6 }}>camera {row.index}</span>}
          {moduleKindLabel(modules[row.id]) && (
            <span className="cell--muted" style={{ marginLeft: 6 }}>{moduleKindLabel(modules[row.id])}</span>
          )}
          {isOnline && row.audio_clip_pct != null && row.audio_clip_pct >= 0.5 && (
            <span className="val--danger" style={{ marginLeft: 6, fontWeight: 600 }}
              title="Audio is clipping on the loudest AudioMoth — lower the gain">
              CLIP {row.audio_clip_pct.toFixed(1)}%
            </span>
          )}
          {isOnline && row.frame_clip_pct != null && row.frame_clip_pct >= 5 && (
            <span className="val--danger" style={{ marginLeft: 6, fontWeight: 600 }}
              title="Frame is over/under-exposed — check exposure and gain">
              EXPOSURE {row.frame_clip_pct.toFixed(0)}%
            </span>
          )}
          {isOnline && restartingBadge(row.supervised_threads)}
          {isOnline && (() => {
            const b = buildBadge(modules[row.id]);
            return b && (
              <span className={`val--${b.cls}`} style={{ marginLeft: 6, fontWeight: 600 }} title={b.title}>
                {b.label}
              </span>
            );
          })()}
          {isOnline && row.hardware_fault && (
            <span className="val--danger" style={{ marginLeft: 6, fontWeight: 600 }}
              title={row.hardware_fault}>
              NO HARDWARE
            </span>
          )}
          <span className="device-id">{row.id}</span>
        </td>
        <td>{connectionCell(connStatus)}</td>
        <td>{isOnline ? activityCell(moduleStatus) : dash}</td>
        {pi ? <>
          <td className="cell--muted" title="This camera's preview port">:{cameraPort(row.id)}</td>
          <td className="cell--muted">{version !== piVersion ? version : ""}</td>
          <td /><td /><td /><td /><td />
        </> : <>
          <td className="cell--muted">{modules[row.id]?.ip ?? "-"}</td>
          <td className="cell--muted">{version}</td>
          <td>{isOnline ? cpuCell(row.cpu_usage) : dash}</td>
          <td>{isOnline ? tempCell(row.cpu_temp, row.throttled) : dash}</td>
          <td>{isOnline ? memoryCell(row.memory_usage, row.memory_total_gb) : dash}</td>
          <td>{isOnline ? diskCell(row.disk_space, row.disk_used_gb, row.disk_total_gb) : dash}</td>
          <td>{isOnline ? ptpPairCell(row.ptp4l_offset_ns, row.phc2sys_offset_ns) : dash}</td>
        </>}
        <td className="cell--muted">{timeAgo(row.last_heartbeat)}</td>
        <td>
          <ModuleActionsMenu id={row.id} name={row.name} isOnline={isOnline}
            scope={pi ? "camera" : "module"} />
        </td>
      </tr>
    );
  };

  // The Pi a set of per-camera modules runs on: its health once, and the
  // Pi-wide actions (sent to camera 0 while it's online).
  const piRow = ({ key, members, primary, target }) => {
    const online = members.filter(r => modules[r.id]?.online);
    const anyOnline = online.length > 0;
    const p = primary;
    const connStatus = !anyOnline ? "offline"
      : online.length < members.length ? "suspected" : (p.status ?? "online");
    return (
      <tr key={`pi-${key}`} className={`system-table__pi-row${expandedPis.has(key) ? " system-table__pi-row--open" : ""}${anyOnline ? "" : " system-table__offline-row"}`}>
        <td>
          <button type="button" className="system-table__pi-toggle"
            aria-expanded={expandedPis.has(key)}
            title={expandedPis.has(key) ? "Hide this Pi's cameras" : "Show this Pi's cameras"}
            onClick={() => togglePi(key)}>
            {expandedPis.has(key) ? "▾" : "▸"}
          </button>
          <span className="system-table__pi-name">
            <span className="device-name">{key}</span>
            <span className="cell--muted">
              Pi · {members.length} cameras{anyOnline && online.length < members.length ? ` (${online.length} online)` : ""}
            </span>
          </span>
        </td>
        <td>{connectionCell(connStatus)}</td>
        <td>{dash}</td>
        <td className="cell--muted">{modules[p.id]?.ip ?? "-"}</td>
        <td className="cell--muted">{modules[p.id]?.version ?? "-"}</td>
        <td>{anyOnline ? cpuCell(p.cpu_usage) : dash}</td>
        <td>{anyOnline ? tempCell(p.cpu_temp, p.throttled) : dash}</td>
        <td>{anyOnline ? memoryCell(p.memory_usage, p.memory_total_gb) : dash}</td>
        <td>{anyOnline ? diskCell(p.disk_space, p.disk_used_gb, p.disk_total_gb) : dash}</td>
        <td>{anyOnline ? ptpPairCell(p.ptp4l_offset_ns, p.phc2sys_offset_ns) : dash}</td>
        <td className="cell--muted">{timeAgo(Math.max(...members.map(r => r.last_heartbeat ?? 0)) || null)}</td>
        <td>
          <ModuleActionsMenu id={target.id} name={`${key} (Pi, ${members.length} cameras)`}
            isOnline={modules[target.id]?.online ?? false} scope="pi" />
        </td>
      </tr>
    );
  };

  return (
    <main className="system-page">
      <div className="system-header">
        <div className="system-tabs" role="tablist">
          {TABS.map(([k, label]) => (
            <button key={k} type="button" role="tab" aria-selected={tab === k}
                    className={`system-tab ${tab === k ? "system-tab--active" : ""}`}
                    onClick={() => setTab(k)}>
              {label}
            </button>
          ))}
        </div>
        {tab === "system" && <div className="system-header-actions">
          <QuickSetupButton className="refresh-btn" />
          <button className="refresh-btn" type="button" onClick={() => {
            refresh();
            socket.emit("send_command", { module_id: "all", type: "get_health", params: {} });
          }}>
            Refresh
          </button>
          <button
            className="refresh-btn"
            type="button"
            onClick={() => setShowDiagnosticsModal(true)}
            disabled={bugReportState === "collecting"}
            title="Diagnostics bundle or PTP offset history"
          >
            {bugReportState === "collecting" ? "Collecting…" : "Export Diagnostics"}
          </button>
          <button
            className="refresh-btn"
            type="button"
            onClick={() => setMendAllTarget(true)}
            disabled={!loggedIn || moduleList.length === 0}
            title={!loggedIn ? "Login required for this action" : "Run mend.sh on every module (not the controller)"}
          >
            {mendAllStatus === "sent" ? "Mend requested" : "Mend All Modules"}
          </button>
          <button
            className="refresh-btn refresh-btn--danger"
            type="button"
            onClick={() => setRebootAllTarget(true)}
            disabled={!loggedIn || moduleList.length === 0}
            title={!loggedIn ? "Login required for this action" : "Reboot every module (not the controller)"}
          >
            {rebootAllStatus === "sent" ? "Reboot requested" : "Reboot All Modules"}
          </button>
        </div>}
      </div>

      {tab === "sync" && <SyncPanel />}
      {tab === "network" && <NetworkPanel />}

      {tab === "system" && <RigCheckSummary rig={rig} />}

      {tab === "system" && <div className="system-table-wrapper">
        <table className="system-table">
          <thead>
            <tr>
              <th>Device</th>
              <th>Connection</th>
              <th>Status</th>
              <th>IP</th>
              <th className="th--version">
                Version
                <button
                  className="th-update-btn"
                  type="button"
                  onClick={() => window.dispatchEvent(new CustomEvent("saviour:open-update-modal"))}
                  disabled={!loggedIn || Object.values(deviceStatuses).some(s => s === "updating" || s === "restarting")}
                  title={!loggedIn ? "Login required for this action" : stagedMeta ? `Staged: ${stagedMeta.version ?? "update"} - click to open update panel` : "Open update panel"}
                >
                  {Object.values(deviceStatuses).some(s => s === "updating" || s === "restarting")
                    ? "Deploying…"
                    : "Update"}
                </button>
              </th>
              <th>CPU</th>
              <th>Temp</th>
              <th>Memory</th>
              <th>Disk</th>
              <th>Time Sync</th>
              <th>Last seen</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {/* Controller row */}
            <tr className="system-table__controller-row">
              <td>
                <span className="device-name">Controller</span>
                {restartingBadge(controllerHealth?.supervised_threads)}
                {/* wlan0/WAN firewall missing (src/controller/firewall_status.py) */}
                {controllerHealth?.firewall?.ok === false && (
                  <div className="val--danger" title={controllerHealth.firewall.detail}>
                    Firewall not active on {controllerHealth.firewall.exposed.join(", ")}
                  </div>
                )}
              </td>
              <td>{connectionCell(controllerHealth ? "online" : "suspected")}</td>
              <td><span className="cell--muted">-</span></td>
              <td className="cell--muted">{controllerHealth?.ip ?? "-"}</td>
              <td className="cell--muted">{controllerHealth?.version ?? "-"}</td>
              <td>{cpuCell(controllerHealth?.cpu_usage)}</td>
              <td>{tempCell(controllerHealth?.cpu_temp, controllerHealth?.throttled)}</td>
              <td>{memoryCell(controllerHealth?.memory_usage, controllerHealth?.memory_total_gb)}</td>
              <td>{diskCell(controllerHealth?.disk_used_pct, controllerHealth?.disk_used_gb, controllerHealth?.disk_total_gb)}</td>
              <td className="system-time-cell">
                {displayedControllerMs != null ? (
                  <>
                    <span className="system-time-value">
                      {new Date(displayedControllerMs).toISOString().slice(11, 19)} UTC
                    </span>
                    <span className="system-time-date">
                      {new Date(displayedControllerMs).toISOString().slice(0, 10)}
                      {controllerDriftMs != null && Math.abs(controllerDriftMs) >= 5000 && (
                        <span className={`hsw-drift ${Math.abs(controllerDriftMs) >= 120000 ? "val--danger" : "val--warn"}`}>
                          {" "}({Math.abs(controllerDriftMs) >= 60000
                            ? `${Math.round(Math.abs(controllerDriftMs) / 60000)}m`
                            : `${Math.round(Math.abs(controllerDriftMs) / 1000)}s`} drift)
                        </span>
                      )}
                    </span>
                  </>
                ) : (
                  <span className="cell--muted">-</span>
                )}
              </td>
              <td className="cell--muted">-</td>
              <td>
                <button
                  type="button"
                  className="action-menu-btn"
                  onClick={() => setShowControllerActions(true)}
                >
                  Actions ▾
                </button>
              </td>
            </tr>

            {/* Module rows, grouped by group (defaults to type) */}
            {groupedModuleRows.length === 0 ? (
              <tr>
                <td colSpan={12} className="system-table__empty">
                  No module health data yet - waiting for first heartbeat
                </td>
              </tr>
            ) : groupedModuleRows.map(({ group, items }) => [
              <tr key={`group-${group}`} className="system-table__group-header">
                <td colSpan={12}>{group}</td>
              </tr>,
              ...items.flatMap((item) => item.kind === "module"
                ? [moduleRow(item.row)]
                : [piRow(item), ...(expandedPis.has(item.key)
                  ? item.members.map((row) => moduleRow(row, item)) : [])]),
            ])}
          </tbody>
        </table>
      </div>}
      {showUpdateProgress && updateDevices.length > 0 && (
        <UpdateProgressModal
          rows={updateDevices.map(({ id, name }) => ({
            id, name, status: deviceStatuses[id], progress: updateProgress[id],
          }))}
          packageSize={stagedMeta?.size_bytes}
          onClose={() => setShowUpdateProgress(false)}
        />
      )}


      {showDiagnosticsModal && (
        <div className="modal-overlay" onClick={() => setShowDiagnosticsModal(false)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            <p className="actions-modal__title">Export Diagnostics</p>

            <p className="modal-subtext">
              Logs, config, health and recording state from the controller and
              every online module, plus the last 24 h of PTP offset history, as
              a single ZIP.
            </p>
            <div className="modal-buttons">
              <button className="save-button" type="button"
                onClick={handleBugReport}
                disabled={bugReportState === "collecting"}>
                {bugReportState === "collecting" ? "Collecting…" : "Download diagnostics bundle"}
              </button>
            </div>

            <div className="actions-modal__divider" style={{ margin: "14px 0" }} />

            <p className="actions-modal__title">PTP offset history</p>
            <p className="modal-subtext">
              Per-module PTP offset samples as CSV, for plotting fleet sync
              quality over an unattended run. Blank or 0 exports the entire
              retained history.
            </p>
            <div className="modal-buttons" style={{ alignItems: "center", gap: "6px" }}>
              <input
                type="number"
                min="0"
                step="1"
                className="ptp-hours-input"
                value={ptpHistoryHours}
                onChange={(e) => setPtpHistoryHours(e.target.value)}
                title="How many hours of PTP history to include (blank/0 = entire retained history)"
              />
              <span>hours</span>
              <button className="save-button" type="button" onClick={handleDownloadPtpHistory}>
                Download CSV
              </button>
            </div>

            <div className="modal-buttons" style={{ marginTop: "12px" }}>
              <button className="save-button" type="button" onClick={() => setShowDiagnosticsModal(false)}>
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      {showControllerActions && (
        <div className="modal-overlay" onClick={() => setShowControllerActions(false)}>
          <div className="modal actions-modal" onClick={e => e.stopPropagation()}>
            <p className="actions-modal__title">Controller</p>
            <div className="actions-modal__list">
              <button type="button" className="actions-modal__item"
                onClick={() => { setShowDiagnosticsModal(true); setShowControllerActions(false); }}
                disabled={bugReportState === "collecting"}>
                <span>{bugReportState === "collecting" ? "Collecting…" : "Export Diagnostics"}</span>
                <span className="actions-modal__hint">Diagnostics bundle, or PTP offset history</span>
              </button>
              <div className="actions-modal__divider" />
              <button type="button" className="actions-modal__item" disabled={!loggedIn}
                title={loggedIn ? undefined : "Login required for this action"}
                onClick={() => { setShowClockModal(true); setShowControllerActions(false); }}>
                <span>Set Time</span>
                <span className="actions-modal__hint">Manually set the controller clock</span>
              </button>
              {controllerBackups.length > 0 && (
                <button type="button" className="actions-modal__item" disabled={!loggedIn}
                  title={loggedIn ? undefined : "Login required for this action"}
                  onClick={() => { setControllerActionTarget("revert"); setShowControllerActions(false); }}>
                  <span>Revert last update</span>
                  <span className="actions-modal__hint">
                    Restore snapshot {controllerBackups[0].version ?? ""} taken{" "}
                    {controllerBackups[0].created_at
                      ? formatUtc(controllerBackups[0].created_at, { year: true })
                      : "before the last update"} and restart
                  </span>
                </button>
              )}
              <button type="button" className="actions-modal__item" disabled={!loggedIn}
                title={loggedIn ? undefined : "Login required for this action"}
                onClick={() => { setControllerActionTarget("restart_service"); setShowControllerActions(false); }}>
                <span>Restart service</span>
                <span className="actions-modal__hint">Restarts the SAVIOUR program - controller does not reboot, reconnects automatically</span>
              </button>
              <button type="button" className="actions-modal__item" disabled={!loggedIn}
                title={loggedIn ? undefined : "Login required for this action"}
                onClick={() => { setControllerActionTarget("mend"); setShowControllerActions(false); }}>
                <span>Run mend</span>
                <span className="actions-modal__hint">Repairs packages, Python env and service file, rebuilds the web UI, then restarts - a few minutes</span>
              </button>
              <button type="button" className="actions-modal__item" disabled={!loggedIn}
                title={loggedIn ? undefined : "Login required for this action"}
                onClick={() => { setControllerActionTarget("reboot"); setShowControllerActions(false); }}>
                <span>Reboot</span>
                <span className="actions-modal__hint">Reboots the controller Pi - reconnects automatically</span>
              </button>
              <div className="actions-modal__divider" />
              <button type="button" className="actions-modal__item actions-modal__item--danger" disabled={!loggedIn}
                title={loggedIn ? undefined : "Login required for this action"}
                onClick={() => { setControllerActionTarget("shutdown"); setShowControllerActions(false); }}>
                <span>Shutdown</span>
                <span className="actions-modal__hint">Powers off the controller - requires manual power cycle to restart</span>
              </button>
            </div>
            <div className="modal-buttons" style={{ marginTop: "8px" }}>
              <button className="save-button" type="button" onClick={() => setShowControllerActions(false)}>Cancel</button>
            </div>
          </div>
        </div>
      )}

      {controllerActionTarget && (
        <div className="modal-overlay" onClick={() => setControllerActionTarget(null)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            {controllerActionTarget === "restart_service" && <>
              <p>Restart the controller service?</p>
              <p className="modal-subtext">The SAVIOUR program will restart. The controller will briefly disconnect then reconnect automatically.</p>
            </>}
            {controllerActionTarget === "mend" && <>
              <p>Run mend on the controller?</p>
              <p className="modal-subtext">Runs mend.sh: installs missing packages, rebuilds the Python environment and the web UI, rewrites the service file, then restarts the SAVIOUR program. Takes a few minutes; this page reconnects when it's back. Refused while a session is active. If a reboot is needed (NVMe / PoE power settings) the log says so.</p>
            </>}
            {controllerActionTarget === "reboot" && <>
              <p>Reboot the controller?</p>
              <p className="modal-subtext">The controller Pi will reboot. It will reconnect automatically after restart. Any active recording sessions will be interrupted.</p>
            </>}
            {controllerActionTarget === "shutdown" && <>
              <p>Shut down the controller?</p>
              <p className="modal-subtext modal-subtext--warn">The controller will power off. A manual power cycle is required to bring it back online. Any active recording sessions will be interrupted.</p>
            </>}
            {controllerActionTarget === "revert" && <>
              <p>Revert the controller to snapshot {controllerBackups[0]?.version ?? ""}?</p>
              <p className="modal-subtext modal-subtext--warn">
                Restores the controller code captured before the most recent update
                ({controllerBackups[0]?.created_at
                  ? formatUtc(controllerBackups[0].created_at, { year: true })
                  : "last update"}), regenerates its service file, and restarts.
                Any active recording sessions will be interrupted.
              </p>
            </>}
            <div className="modal-buttons">
              <button className="reset-button" type="button" onClick={handleControllerActionConfirm}>
                {controllerActionTarget === "restart_service" ? "Restart"
                  : controllerActionTarget === "mend" ? "Run mend"
                  : controllerActionTarget === "reboot" ? "Reboot"
                  : controllerActionTarget === "revert" ? "Revert"
                  : "Shutdown"}
              </button>
              <button className="save-button" type="button" onClick={() => setControllerActionTarget(null)}>Cancel</button>
            </div>
          </div>
        </div>
      )}

      {showClockModal && (
        <ClockModal
          driftMs={controllerDriftMs}
          controllerTime={displayedControllerMs ? new Date(displayedControllerMs).toISOString() : controllerHealth?.controller_time}
          onClose={() => setShowClockModal(false)}
        />
      )}

      {rebootAllTarget && (
        <div className="modal-overlay" onClick={() => setRebootAllTarget(false)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            <p>Reboot all {moduleList.length} module(s)?</p>
            {recordingCount > 0 && (
              <p className="modal-subtext val--danger">
                {recordingCount} module(s) are recording now: their recordings will be interrupted.
              </p>
            )}
            <p className="modal-subtext">
              Each module goes offline for about a minute and reconnects by itself. The
              controller is not included: use its own Actions menu for that.
            </p>
            <div className="modal-buttons">
              <button className="reset-button" type="button" onClick={handleRebootAllConfirm}>Reboot all</button>
              <button className="save-button" type="button" onClick={() => setRebootAllTarget(false)}>Cancel</button>
            </div>
          </div>
        </div>
      )}

      {mendAllTarget && (
        <div className="modal-overlay" onClick={() => setMendAllTarget(false)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            <p>Run mend on all {moduleList.length} module(s)?</p>
            <p className="modal-subtext">
              Rebuilds dependencies, regenerates each module's service file, and restarts its
              service. Takes a few minutes per module; each will briefly go offline then
              reconnect automatically. The controller itself is not included -- use its own
              Actions menu to mend/update it separately.
            </p>
            <div className="modal-buttons">
              <button className="reset-button" type="button" onClick={handleMendAllConfirm}>Run mend</button>
              <button className="save-button" type="button" onClick={() => setMendAllTarget(false)}>Cancel</button>
            </div>
          </div>
        </div>
      )}

    </main>
  );
}
