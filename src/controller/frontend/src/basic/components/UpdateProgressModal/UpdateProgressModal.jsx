import { useEffect, useState } from "react";
import "./UpdateProgressModal.css";

// Shown while/after an "update all" action (module deploy, controller
// update/revert, or ModuleList's own Update All) is in flight. The caller
// owns tracking status per device -- this just presents it as a modal
// instead of a table left sitting on the page, so it reads as a step that
// follows the action that started it rather than a side effect elsewhere.
//
// `rows`: [{ id, name, status, progress }], where status is
//   "updating" | "restarting" | { success, output } | undefined (pending)
// and progress (optional, modules only) is the latest module_update_progress
//   { stage, pct, bytes, total, attempt, output, startedAt, restartAt }.
// `packageSize`: the staged package's size in bytes, for the summary line.

const STAGES = {
  sent:        "Sent, waiting for the module",
  downloading: "Downloading",
  retrying:    "Download failed, retrying",
  unpacking:   "Unpacking",
  installing:  "Installing files",
  restarting:  "Restarting",
  sibling:     "Restarting with camera 0",
};

const mb = (b) => (b == null ? "?" : `${(b / 1e6).toFixed(b < 1e7 ? 1 : 0)} MB`);

function elapsed(ms) {
  if (ms == null || ms < 0) return "";
  const s = Math.floor(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

function StageCell({ status, progress, now }) {
  const inFlight = status === "updating" || status === "restarting";
  if (!inFlight) {
    if (status?.success) return <span className="val--ok">&#10003; Updated</span>;
    if (status) return <span className="val--danger">&#10007; Failed</span>;
    return <span className="update-progress-modal__muted">Pending…</span>;
  }
  const stage = status === "restarting" && progress?.stage !== "sibling"
    ? "restarting" : progress?.stage;
  const label = STAGES[stage] ?? (status === "restarting" ? "Restarting" : "Updating");
  const pct = stage === "downloading" ? progress?.pct : null;
  const since = progress?.restartAt && status === "restarting" ? progress.restartAt : progress?.startedAt;
  return (
    <div className="update-progress-modal__stage">
      <span>
        {label}{pct != null ? ` ${pct}%` : "…"}
        {since && <span className="update-progress-modal__muted"> · {elapsed(now - since)}</span>}
      </span>
      {stage === "downloading" && (
        <>
          <div className="update-progress-modal__bar">
            <div className="update-progress-modal__bar-fill" style={{ width: `${pct ?? 0}%` }} />
          </div>
          {progress?.bytes != null && (
            <span className="update-progress-modal__muted update-progress-modal__small">
              {mb(progress.bytes)} of {mb(progress.total)}
            </span>
          )}
        </>
      )}
    </div>
  );
}

export default function UpdateProgressModal({ rows, onClose, packageSize }) {
  // Tick for elapsed times while anything is in flight.
  const inFlight = rows.some(r => r.status === "updating" || r.status === "restarting");
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!inFlight) return undefined;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [inFlight]);

  // Escape closes it like the overlay click (the update carries on).
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape") onClose?.(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const done = rows.filter(r => r.status?.success).length;
  const failed = rows.filter(r => r.status && typeof r.status === "object" && !r.status.success).length;
  const modules = rows.filter(r => r.id !== "controller").length;

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal update-progress-modal" onClick={(e) => e.stopPropagation()}>
        <p className="update-progress-modal__title">Update progress</p>
        <p className="update-progress-modal__summary">
          {done} of {rows.length} updated{failed ? `, ${failed} failed` : ""}
          {inFlight ? " · in progress" : ""}
        </p>
        {modules > 1 && inFlight && (
          <p className="update-progress-modal__note">
            Modules update in parallel: each downloads the package
            {packageSize ? ` (${mb(packageSize)})` : ""} from the controller at the
            same time, unpacks and installs it, then restarts. A module counts as
            updated once it is back up.
          </p>
        )}
        <div className="update-progress-modal__table-wrap">
          <table className="update-progress-modal__table">
            <thead>
              <tr>
                <th>Device</th>
                <th>Progress</th>
                <th>Output</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(({ id, name, status, progress }) => {
                const isInProgress = status === "updating" || status === "restarting";
                const output = !isInProgress ? status?.output
                  : progress?.stage === "retrying" || progress?.stage === "sibling" ? progress.output : "";
                return (
                  <tr key={id}>
                    <td><span className="update-progress-modal__name">{name}</span></td>
                    <td><StageCell status={status} progress={progress} now={now} /></td>
                    <td><div className="update-progress-modal__output" title={output || undefined}>{output}</div></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        <div className="modal-buttons" style={{ marginTop: "12px" }}>
          <button className="save-button" type="button" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}
