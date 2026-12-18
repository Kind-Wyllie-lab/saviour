import { useEffect, useRef, useState } from "react";
import socket from "/src/socket";
import { confirmIfOtherAdmins } from "/src/clients";
import useReleaseCheck from "/src/hooks/useReleaseCheck";
import { downloadRelease } from "/src/basic/utils/releaseDownload";
import "./ReleaseUpdate.css";

// One-button rig update from the release site (plans/rig-updates.md): this
// browser downloads the release (the rig needs no internet), uploads it to
// the controller, which checks it is exactly what was published, installs it,
// restarts and then rolls the same build out to every module by itself.

const CHUNK_SIZE = 256 * 1024;

const fmtMB = (b) => `${(b / 1048576).toFixed(b < 10485760 ? 1 : 0)} MB`;
const fmtAgo = (ms) => {
  const s = Math.round((Date.now() - ms) / 1000);
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 129600) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
};

const STEP_LABEL = {
  download: "Downloading from the release site",
  upload: "Sending to the controller",
  install: "Installing and restarting the controller",
  modules: "Controller updated: it is now updating every module",
};

function uploadPackage(file, release, onProgress) {
  return new Promise((resolve, reject) => {
    const total = Math.ceil(file.size / CHUNK_SIZE);
    const done = (fn) => (x) => {
      socket.off("upload_update_progress", onProg);
      socket.off("upload_update_complete", onOk);
      socket.off("upload_update_error", onErr);
      socket.off("auth_required", onAuth);
      fn(x);
    };
    const onProg = ({ received }) => onProgress(received / total);
    const onOk = done(resolve);
    const onErr = done((e) => reject(new Error(e?.error || "Upload refused")));
    const onAuth = done(() => reject(new Error("Login required: sign in and try again")));
    socket.on("upload_update_progress", onProg);
    socket.on("upload_update_complete", onOk);
    socket.on("upload_update_error", onErr);
    socket.on("auth_required", onAuth);
    socket.emit("upload_update_start", {
      filename: file.name, total_chunks: total, total_bytes: file.size,
      expected_sha256: release.sha256, tag: release.tag,
    });
    (async () => {
      for (let i = 0; i < total; i++) {
        const bytes = await file.slice(i * CHUNK_SIZE, (i + 1) * CHUNK_SIZE).arrayBuffer();
        socket.emit("upload_update_chunk", { index: i, data: bytes });
        await new Promise((r) => setTimeout(r, 0));
      }
    })();
  });
}

export default function ReleaseUpdate({ recording = false }) {
  const rc = useReleaseCheck();
  const [confirming, setConfirming] = useState(false);
  const [step, setStep] = useState(null); // download | upload | install | modules
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState(null);
  const abortRef = useRef(null);

  // The controller restarts during "install": reconnecting means it is back.
  useEffect(() => {
    if (step !== "install") return;
    let dropped = false;
    const onDisconnect = () => { dropped = true; };
    const onConnect = () => { if (dropped) setStep("modules"); };
    const onError = ({ error: e }) => { setError(e || "Install failed"); setStep(null); };
    socket.on("disconnect", onDisconnect);
    socket.on("connect", onConnect);
    socket.on("deploy_update_error", onError);
    return () => {
      socket.off("disconnect", onDisconnect);
      socket.off("connect", onConnect);
      socket.off("deploy_update_error", onError);
    };
  }, [step]);

  // Back on the new build: reload so this page runs the new frontend too.
  useEffect(() => {
    if (step !== "modules") return;
    const t = setTimeout(() => window.location.reload(), 4000);
    return () => clearTimeout(t);
  }, [step]);

  const start = async () => {
    setConfirming(false);
    if (!confirmIfOtherAdmins("Update the rig (controller and every module restart)")) return;
    const release = rc.latest;
    setError(null);
    abortRef.current = new AbortController();
    try {
      setStep("download"); setProgress(0);
      const file = await downloadRelease(rc.baseUrl, release, {
        signal: abortRef.current.signal,
        onProgress: ({ done, total }) => setProgress(total ? done / total : 0),
      });
      setStep("upload"); setProgress(0);
      await uploadPackage(file, release, setProgress);
      setStep("install");
      socket.emit("deploy_update_to_controller", { then_modules: true });
    } catch (e) {
      setStep(null);
      setError(e?.name === "AbortError" ? "Cancelled" : (e?.message === "Failed to fetch"
        ? "Couldn't download from the release site from this computer" : String(e?.message || e)));
    }
  };

  const busy = !!step;
  const latest = rc.latest;

  return (
    <section className="release-update">
      <div className="release-update__head">
        <span className="release-update__title">Releases</span>
        <button type="button" className="release-update__check" disabled={rc.checking || busy || !rc.baseUrl}
          onClick={rc.check}>
          {rc.checking ? "Checking…" : "Check for updates"}
        </button>
      </div>
      <a className="release-update__help release-update__muted" href="/guide#updating"
        target="_blank" rel="noreferrer">How updates work</a>

      {!latest && !rc.error && (
        <p className="release-update__line">
          {rc.checking ? "Checking the release site…" : "Not checked yet from this computer."}
        </p>
      )}
      {rc.error && <p className="release-update__line release-update__line--warn">{rc.error}{latest ? " (showing the last answer)" : ""}</p>}

      {latest && !busy && (rc.available ? (confirming ? null : (
        <div className="release-update__offer">
          <div>
            <strong>{latest.tag}</strong> is available
            <span className="release-update__muted"> · released {latest.date?.slice(0, 10)} · {fmtMB(latest.size)}</span>
            {latest.notes_url && (<> · <a href={latest.notes_url} target="_blank" rel="noreferrer">What's new</a></>)}
          </div>
          <button type="button" className="save-button release-update__go" disabled={recording}
            title={recording ? "Stop the session first: the rig restarts" : undefined}
            onClick={() => setConfirming(true)}>
            Update rig to {latest.tag}
          </button>
        </div>
      )) : (
        <p className="release-update__line">
          {rc.isDevBuild
            ? <>This rig runs a development build ({rc.running}), past the newest release ({latest.tag}).</>
            : <>Up to date: {latest.tag} is the newest release.</>}
          {rc.checkedAt && <span className="release-update__muted"> Checked {fmtAgo(rc.checkedAt)}.</span>}
        </p>
      ))}

      {busy && (
        <div className="release-update__progress">
          <div className="release-update__steps">
            {["download", "upload", "install", "modules"].map((s, i, all) => {
              const at = all.indexOf(step);
              return (
                <span key={s} className={`release-update__step${i < at ? " is-done" : i === at ? " is-now" : ""}`}>
                  {i + 1}
                </span>
              );
            })}
            <span className="release-update__step-label">{STEP_LABEL[step]}…</span>
          </div>
          {(step === "download" || step === "upload") && (<>
            <div className="update-progress-bar">
              <div className="update-progress-fill" style={{ width: `${Math.round(progress * 100)}%` }} />
            </div>
            {step === "download" && latest && (
              <span className="release-update__muted">
                {fmtMB(progress * latest.size)} of {fmtMB(latest.size)}{" "}
                <button type="button" className="release-update__link" onClick={() => abortRef.current?.abort()}>Cancel</button>
              </span>
            )}
          </>)}
          {step === "install" && <p className="release-update__muted">This page reconnects on its own (about a minute).</p>}
          {step === "modules" && <p className="release-update__muted">Reloading this page on the new version. Modules take a minute or two; the System page shows each one.</p>}
        </div>
      )}

      {error && <p className="update-error">{error}</p>}

      {confirming && latest && (
        <div className="release-update__confirm" role="dialog" aria-label="Confirm update">
          <p>
            Update this rig from <code>{rc.running}</code> to <code>{latest.tag}</code>?
          </p>
          <ul>
            <li>This computer downloads {fmtMB(latest.size)} and sends it to the controller, which checks it is the published release.</li>
            <li>The controller backs up its current code (revert from the System page), installs, rebuilds and restarts.</li>
            <li>Then every module updates and restarts. Recording isn't possible for a few minutes.</li>
          </ul>
          <div className="modal-buttons">
            <button type="button" className="save-button" onClick={() => setConfirming(false)}>Cancel</button>
            <button type="button" className="save-button release-update__go" onClick={start}>Update rig</button>
          </div>
        </div>
      )}
    </section>
  );
}
