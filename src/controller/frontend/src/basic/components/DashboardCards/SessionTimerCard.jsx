import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router";
import socket from "/src/socket";
import useSessions from "/src/hooks/useSessions";
import useModules from "/src/hooks/useModules";
import useIsLoggedIn from "/src/hooks/useIsLoggedIn";
import useExperimentTitle from "/src/hooks/useExperimentTitle";
import usePersistedState from "/src/hooks/usePersistedState";
import useRigCheck, { confirmRigShortfall } from "/src/hooks/useRigCheck";
import useTTLLines from "/src/hooks/useTTLLines";
import { confirmIfOtherAdmins } from "/src/clients";
import { syncApplication, syncWarnings } from "/src/basic/utils/ttlApplications";
import { useProtocolLibrary } from "/src/basic/components/Protocol/protocolLibrary";
import { checkForSession } from "/src/basic/components/Protocol/protocolModules";
import { parseStamp } from "/src/basic/utils/time";
import "./DashboardCards.css";

// Recording card, one card in three states:
//   idle       start a session on every module: name (the experiment's, set
//              on the Recording page), length and protocol, then "New
//              session". Guests see the last session.
//   pending    the modules' readiness, then "Start recording" (or Cancel).
//   recording  elapsed time in big digits (they grow with the card, to read
//              from across the room), time left, a dot per module, Stop.
// The full form (target, external sync, schedules, metadata) stays on the
// Recording page. Its length, protocol and external sync choices are
// shared with this card (same remembered values).

const hms = (secs) => {
  const s = Math.max(0, Math.floor(secs));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const pad = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${pad(m)}:${pad(s % 60)}`;
};
const ago = (secs) => {
  if (secs < 90) return `${Math.round(secs)} s ago`;
  if (secs < 5400) return `${Math.round(secs / 60)} min ago`;
  if (secs < 172800) return `${Math.round(secs / 3600)} h ago`;
  return `${Math.round(secs / 86400)} days ago`;
};
const startOf = (s) => parseStamp(s.recording_start_at ?? s.start_time)?.getTime() ?? 0;

export default function SessionTimerCard() {
  const { sessionList } = useSessions();
  const { modules } = useModules();
  const loggedIn = useIsLoggedIn();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(t);
  }, []);

  const live = useMemo(() => sessionList
    .filter((s) => s.state === "active" || s.state === "error")
    .sort((a, b) => startOf(b) - startOf(a)), [sessionList]);
  const pending = useMemo(() => sessionList.filter((s) => s.state === "pending")
    .sort((a, b) => String(b.session_name).localeCompare(String(a.session_name))), [sessionList]);
  const last = useMemo(() => sessionList
    .filter((s) => s.state === "stopped")
    .sort((a, b) => (b.stopped_epoch ?? 0) - (a.stopped_epoch ?? 0))[0] ?? null, [sessionList]);

  const [error, setError] = useState(null);
  useEffect(() => {
    const onError = (d) => setError(d?.error || "The controller refused that.");
    socket.on("session_error", onError);
    return () => socket.off("session_error", onError);
  }, []);
  useEffect(() => {
    if (!error) return undefined;
    const t = setTimeout(() => setError(null), 12000);
    return () => clearTimeout(t);
  }, [error]);

  const session = live[0] ?? null;
  const head = (state, cls, extra) => (
    <div className="dcard__head">
      <span className="dcard__title">Recording</span>
      {state && <span className={cls}>{state}</span>}
      {extra}
      <Link to="/recording" className="dcard-rec__open" title="Open the Recording page">Recording page</Link>
    </div>
  );
  const errorLine = error && <div className="dcard-rec__error" role="alert">{error}</div>;

  if (session) {
    return <Live session={session} more={live.length - 1} modules={modules} now={now}
      loggedIn={loggedIn} head={head} errorLine={errorLine} />;
  }
  if (pending.length) {
    return <Pending session={pending[0]} modules={modules} loggedIn={loggedIn}
      head={head} errorLine={errorLine} onError={setError} />;
  }
  return <Idle last={last} now={now} modules={modules} loggedIn={loggedIn}
    head={head} errorLine={errorLine} onError={setError} />;
}

function Idle({ last, now, modules, loggedIn, head, errorLine, onError }) {
  const { experimentName, experimenter } = useExperimentTitle();
  const rig = useRigCheck();
  const { lines: ttlLines } = useTTLLines();
  const library = useProtocolLibrary();
  // The Recording page's remembered choices, so the two never disagree.
  const [mode, setMode] = usePersistedState("saviour_session_form_mode", "immediate");
  const [durH, setDurH] = usePersistedState("saviour_session_form_duration_h", "0");
  const [durM, setDurM] = usePersistedState("saviour_session_form_duration_m", "10");
  const [durS, setDurS] = usePersistedState("saviour_session_form_duration_s", "0");
  const [protocolName, setProtocolName] = usePersistedState("saviour_session_form_protocol", "");
  const [externalSync] = usePersistedState("saviour_session_form_external_sync", "");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!busy) return undefined;
    const t = setTimeout(() => setBusy(false), 8000);
    return () => clearTimeout(t);
  }, [busy]);

  const timed = mode === "timed";
  const minutes = parseInt(durH || 0, 10) * 60 + parseInt(durM || 0, 10) + parseInt(durS || 0, 10) / 60;
  const setMinutes = (v) => {
    const total = Math.max(0, Math.round((parseFloat(v) || 0) * 60));
    setDurH(String(Math.floor(total / 3600)));
    setDurM(String(Math.floor((total % 3600) / 60)));
    setDurS(String(total % 60));
  };
  const items = library.items ?? [];
  const protocol = items.find((i) => i.name === protocolName)?.protocol ?? null;
  const missing = !!protocolName && library.items !== null && !protocol;
  const online = Object.values(modules).filter((m) => m.online !== false);
  const check = useMemo(() => checkForSession(protocol, online, timed ? minutes : null),
    [protocol, online, timed, minutes]);
  const busyModules = online.filter((m) => m.status === "RECORDING").length;
  const problem = !experimentName ? "Set the experiment name on the Recording page first"
    : !online.length ? "No modules online"
    : busyModules ? "A module is already recording"
    : timed && !(minutes > 0) ? "Give the session a length"
    : missing ? `"${protocolName}" isn't in the protocol library any more`
    : check.errors[0] ?? null;

  const create = () => {
    if (problem) return;
    if (!confirmIfOtherAdmins("Start this session")) return;
    if (!confirmRigShortfall(rig, "Create this session",
      { externalSync, syncWarnings: syncWarnings(ttlLines, syncApplication(externalSync)) })) return;
    onError(null);
    setBusy(true);
    socket.emit("create_session", {
      target: "all",
      session_name: experimentName,
      duration_minutes: timed ? minutes : null,
      researcher: experimenter || null,
      protocol: protocolName || null,
      external_sync: externalSync || null,
    });
  };

  return (
    <div className="dcard dcard-session dcard-rec card">
      {head(loggedIn ? "Idle" : null, "is-muted")}
      {loggedIn ? (
        <div className="dcard-rec__form">
          <span className="dcard-rec__label">Name</span>
          <span className="dcard-rec__value" title={experimentName || ""}>
            {experimentName || <span className="is-warn">not set</span>}
          </span>
          <span className="dcard-rec__label">Length</span>
          <span className="dcard-rec__value">
            <select value={timed ? "timed" : "immediate"} aria-label="Session length"
              onChange={(e) => setMode(e.target.value === "timed" ? "timed" : "immediate")}>
              <option value="immediate">Until stopped</option>
              <option value="timed">Timed</option>
            </select>
            {timed && (
              <>
                <input type="number" min="0.1" step="1" className="dcard-rec__minutes"
                  aria-label="Minutes" value={Number.isFinite(minutes) ? +minutes.toFixed(2) : ""}
                  onChange={(e) => setMinutes(e.target.value)} /> min
              </>
            )}
          </span>
          <span className="dcard-rec__label">Protocol</span>
          <span className="dcard-rec__value">
            <select value={missing ? "" : protocolName} aria-label="Protocol"
              onChange={(e) => setProtocolName(e.target.value)}>
              <option value="">None</option>
              {items.map((i) => <option key={i.name} value={i.name}>{i.name}</option>)}
            </select>
          </span>
        </div>
      ) : null}
      {errorLine}
      {loggedIn ? (
        <div className="dcard-rec__actions">
          <button type="button" className="dcard-rec__btn dcard-rec__btn--go" onClick={create}
            disabled={!!problem || busy}
            title={problem ?? `Create a session on all ${online.length} online modules; Start recording comes next, once they're checked`}>
            {busy ? "Creating…" : "New session"}
          </button>
          <span className="dcard-rec__hint">
            {problem ?? `All ${online.length} modules${externalSync ? ` · external sync: ${externalSync}` : ""}`}
          </span>
        </div>
      ) : (
        <>
          <div className="dcard-session__time is-idle">Idle</div>
          <div className="dcard-session__meta is-muted">
            {last ? <>Last: {last.session_name}{last.stopped_epoch ? ` · stopped ${ago(now / 1000 - last.stopped_epoch)}` : ""}</>
              : "No sessions yet"}
          </div>
        </>
      )}
    </div>
  );
}

function Pending({ session, modules, loggedIn, head, errorLine, onError }) {
  const name = session.session_name;
  const rows = (session.modules ?? []).map((id) => {
    const m = modules[id];
    const status = !m || m.online === false ? "OFFLINE" : m.status;
    return { id, name: m?.name ?? id, status, message: m?.ready_message };
  });
  const allReady = rows.length > 0 && rows.every((r) => r.status === "READY");
  const ids = rows.map((r) => r.id).join(",");
  // Check the modules when the session appears, and again every 20 s while
  // any isn't ready (as the session page does).
  useEffect(() => {
    if (!loggedIn || !ids) return undefined;
    const run = () => socket.emit("check_ready", { modules: ids.split(",") });
    run();
    const t = setInterval(run, 20000);
    return () => clearInterval(t);
  }, [loggedIn, ids]);
  const [starting, setStarting] = useState(false);
  useEffect(() => {
    if (!starting) return undefined;
    const t = setTimeout(() => setStarting(false), 15000);
    return () => clearTimeout(t);
  }, [starting]);

  const start = () => {
    if (!confirmIfOtherAdmins("Start recording")) return;
    onError(null);
    setStarting(true);
    socket.emit("force_start_session", { session_name: name });
  };
  const cancel = () => {
    if (!window.confirm(`Cancel session ${name}? Nothing has been recorded yet.`)) return;
    socket.emit("delete_session", { session_name: name, delete_files: true });
  };
  const notReady = rows.filter((r) => r.status !== "READY");

  return (
    <div className="dcard dcard-session dcard-rec card">
      {head(allReady ? "Ready to start" : "Checking modules", allReady ? "is-ok" : "is-warn")}
      <div className="dcard-session__meta">
        <span className="dcard__sub" title={name}>{name}</span>
        {session.duration_minutes ? <span className="is-muted">{hms(session.duration_minutes * 60)}</span> : null}
        {session.protocol ? <span className="is-muted">Protocol {session.protocol}</span> : null}
      </div>
      <div className="dcard-session__dots dcard-rec__dots">
        {rows.map((r) => (
          <span key={r.id} title={r.status === "NOT_READY" && r.message ? r.message : r.status}>
            <span className={`dcard-dot ${r.status === "READY" ? "is-rec" : r.status === "OFFLINE" || r.status === "NOT_READY" ? "is-bad" : "is-wait"}`} />
            {r.name}
          </span>
        ))}
      </div>
      {notReady.some((r) => r.status === "NOT_READY" && r.message) && (
        <div className="dcard-rec__hint is-warn">
          {notReady.filter((r) => r.message).slice(0, 2).map((r) => `${r.name}: ${r.message}`).join(" · ")}
        </div>
      )}
      {errorLine}
      {loggedIn && (
        <div className="dcard-rec__actions">
          <button type="button" className="dcard-rec__btn dcard-rec__btn--go" onClick={start}
            disabled={!allReady || starting}
            title={allReady ? "Begin recording now" : "Waiting for every module to pass its readiness check"}>
            {starting ? "Starting…" : "Start recording"}
          </button>
          <button type="button" className="dcard-rec__btn" onClick={cancel}>Cancel</button>
        </div>
      )}
    </div>
  );
}

function Live({ session, more, modules, now, loggedIn, head, errorLine }) {
  const start = parseStamp(session.recording_start_at ?? session.start_time);
  const elapsed = start ? (now - start.getTime()) / 1000 : 0;
  const fault = session.state === "error";
  const recovered = !fault && !!session.error_time;
  const left = session.timed_stop_at ? session.timed_stop_at - now / 1000 : null;
  const dots = (session.modules ?? []).map((id) => {
    const m = modules[id];
    const cls = !m || m.online === false ? "is-off" : m.status === "RECORDING" ? "is-rec"
      : fault ? "is-bad" : "is-wait";
    return { id, name: m?.name ?? id, cls };
  });
  const recording = dots.filter((d) => d.cls === "is-rec").length;
  const [stopping, setStopping] = useState(false);
  useEffect(() => {
    if (!stopping) return undefined;
    const t = setTimeout(() => setStopping(false), 15000);
    return () => clearTimeout(t);
  }, [stopping]);
  const stop = () => {
    if (!window.confirm(`Stop session ${session.session_name}?`)) return;
    if (!confirmIfOtherAdmins("Stop this session")) return;
    setStopping(true);
    socket.emit("stop_session", { session_name: session.session_name });
  };

  return (
    <div className="dcard dcard-session dcard-rec card">
      {head(fault ? "Fault" : elapsed < 0 ? "Starting" : recovered ? "Recording (recovered)" : "Recording",
        fault ? "is-bad" : recovered ? "is-warn" : "is-ok",
        more > 0 && <span className="dcard__sub">+{more} more</span>)}
      <div className={`dcard-session__time ${fault ? "is-bad" : ""}`}>
        {elapsed < 0 ? `-${hms(-elapsed)}` : hms(elapsed)}
      </div>
      <div className="dcard-session__meta">
        <span className="dcard__sub" title={session.session_name}>{session.session_name}</span>
        {left != null && <span className={left < 60 ? "is-warn" : "is-muted"}>{left > 0 ? `${hms(left)} left` : "ending…"}</span>}
        <span className={recording < dots.length ? "is-warn" : "is-muted"}>{recording}/{dots.length} recording</span>
      </div>
      {fault && session.error_message && <div className="dcard-rec__hint is-bad">{session.error_message}</div>}
      {dots.length > 0 && dots.length <= 12 && (
        <div className="dcard-session__dots" style={{ marginTop: 4 }}>
          {dots.map((d) => (
            <span key={d.id} title={d.id}><span className={`dcard-dot ${d.cls}`} />{d.name}</span>
          ))}
        </div>
      )}
      {errorLine}
      {loggedIn && (
        <div className="dcard-rec__actions">
          <button type="button" className="dcard-rec__btn dcard-rec__btn--stop" onClick={stop}
            disabled={stopping}>{stopping ? "Stopping…" : "Stop"}</button>
        </div>
      )}
    </div>
  );
}
