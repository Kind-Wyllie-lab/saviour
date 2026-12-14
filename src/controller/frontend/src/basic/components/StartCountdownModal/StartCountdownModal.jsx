import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router";
import useSessions from "/src/hooks/useSessions";
import useModules from "/src/hooks/useModules";
import useClockOnce from "/src/hooks/useClockOnce";
import "./StartCountdownModal.css";

// A big countdown to the moment a session's modules begin recording. Start
// tells every module to begin at recording_start_at (LEAD_SECS, 3 s, after
// Start was pressed, in controller time); this counts down to it on every
// screen showing the UI, then says "Recording" with how many modules are,
// and closes itself. Click anywhere to close it sooner. When the count
// reaches zero the page moves to the Dashboard (once per start), so
// "Recording" closes onto the live view.

const AFTER_SECS = 2.5;  // how long "Recording" stays up after the start

export default function StartCountdownModal() {
  const { sessionList } = useSessions();
  const { modules } = useModules();
  const clock = useClockOnce();
  const [now, setNow] = useState(() => Date.now());
  const [dismissed, setDismissed] = useState(() => new Set());

  const nowS = (now + (clock?.driftMs ?? 0)) / 1000;
  const session = useMemo(() => sessionList
    .filter((s) => s.state === "active" && s.recording_start_at
      && !dismissed.has(`${s.session_name}@${s.recording_start_at}`)
      && s.recording_start_at - nowS > -AFTER_SECS
      && s.recording_start_at - nowS < 60)
    .sort((a, b) => a.recording_start_at - b.recording_start_at)[0] ?? null,
  [sessionList, dismissed, nowS]);
  const sessionKey = session ? `${session.session_name}@${session.recording_start_at}` : null;

  // Tick only while a start is coming up or just happened.
  const upcoming = sessionList.some((s) => s.state === "active" && s.recording_start_at
    && s.recording_start_at - nowS > -AFTER_SECS && s.recording_start_at - nowS < 60);
  useEffect(() => {
    if (!upcoming) return undefined;
    const id = setInterval(() => setNow(Date.now()), 100);
    return () => clearInterval(id);
  }, [upcoming]);
  // Watch for a session going active (its start lands in a new session list).
  useEffect(() => { setNow(Date.now()); }, [sessionList]);

  const navigate = useNavigate();
  const { pathname } = useLocation();
  const navigatedFor = useRef(null);
  const reachedStart = !!session && session.recording_start_at - nowS <= 0;
  useEffect(() => {
    if (!reachedStart || navigatedFor.current === sessionKey) return;
    navigatedFor.current = sessionKey;
    if (pathname !== "/") navigate("/");
  }, [reachedStart, sessionKey, pathname, navigate]);

  if (!session) return null;
  const remaining = session.recording_start_at - nowS;
  const started = remaining <= 0;
  const ids = session.modules ?? [];
  const recording = ids.filter((id) => modules[id]?.status === "RECORDING").length;
  const close = () => setDismissed((d) => new Set(d).add(sessionKey));

  return (
    <div className="modal-overlay start-countdown-overlay" onClick={close}>
      <div className={`modal start-countdown${started ? " start-countdown--started" : ""}`}
        role="alertdialog" aria-live="assertive" aria-label="Recording start">
        <div className="start-countdown__session">{session.session_name}</div>
        {started ? (
          <>
            <div className="start-countdown__big start-countdown__big--rec">
              <span className="start-countdown__dot" />Recording
            </div>
            <div className="start-countdown__sub">
              {ids.length ? `${recording}/${ids.length} modules recording` : "Started"}
            </div>
          </>
        ) : (
          <>
            <div className="start-countdown__sub">Recording starts in</div>
            <div className="start-countdown__big">{Math.ceil(remaining)}</div>
          </>
        )}
        <div className="start-countdown__hint">Click to close</div>
      </div>
    </div>
  );
}
