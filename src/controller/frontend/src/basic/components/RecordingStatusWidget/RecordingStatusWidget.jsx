import React, { useState, useEffect, useMemo } from "react";
import { useNavigate } from "react-router";
import useSessions from "/src/hooks/useSessions";
import useModules from "/src/hooks/useModules";
import useHealth from "/src/hooks/useHealth";
// This widget's markup uses .hrc/.hrc-bar/.hrc-dot/etc., defined in
// HabitatRecordingControl.css — without this import those classes don't
// exist in the bundle at all unless the active variant happens to be
// habitat, so the bar renders as unstyled, unspaced text.
import "/src/habitat/components/HabitatRecordingControl/HabitatRecordingControl.css";
import "./RecordingStatusWidget.css";
import StartCountdownModal from "/src/basic/components/StartCountdownModal/StartCountdownModal";
import { formatUtcTime, parseStamp } from "/src/basic/utils/time";

const parseTimestamp = parseStamp;

function formatElapsed(totalSeconds) {
  const h = Math.floor(totalSeconds / 3600);
  const min = Math.floor((totalSeconds % 3600) / 60);
  const sec = totalSeconds % 60;
  const mm = String(min).padStart(2, "0");
  const ss = String(sec).padStart(2, "0");
  return h > 0 ? `${h}h ${mm}m ${ss}s` : `${mm}m ${ss}s`;
}

function formatTime(date) {
  if (!date) return "-";
  return formatUtcTime(date, { utc: true });
}

// Below this many seconds remaining, the countdown switches to its "soon"
// styling so an imminent stop reads as visually distinct, not just a
// smaller number in the same muted style.
const COUNTDOWN_SOON_SECS = 60;

function Countdown({ timedStopAt }) {
  const [remaining, setRemaining] = useState(() => Math.max(0, Math.floor(timedStopAt - Date.now() / 1000)));
  useEffect(() => {
    const id = setInterval(() => setRemaining(Math.max(0, Math.floor(timedStopAt - Date.now() / 1000))), 1000);
    return () => clearInterval(id);
  }, [timedStopAt]);
  if (remaining <= 0) {
    return <span className="rsw-countdown rsw-countdown--soon"> · ending…</span>;
  }
  const h = Math.floor(remaining / 3600);
  const m = Math.floor((remaining % 3600) / 60);
  const s = remaining % 60;
  const label = h > 0
    ? `${h}h ${String(m).padStart(2,"0")}m ${String(s).padStart(2,"0")}s`
    : `${String(m).padStart(2,"0")}m ${String(s).padStart(2,"0")}s`;
  return (
    <span className={`rsw-countdown ${remaining <= COUNTDOWN_SOON_SECS ? "rsw-countdown--soon" : ""}`}>
      {" "}· {label} left
    </span>
  );
}

function SessionEntry({ session, modules, moduleHealth }) {
  const [elapsed, setElapsed] = useState(0);
  const [leadIn, setLeadIn] = useState(false);
  const isError = session.state === "error";
  const hasPastFault = !isError && !!session.error_time;

  useEffect(() => {
    // recording_start_at is when modules actually begin recording;
    // start_time is when Start was pressed (LEAD_SECS earlier).
    const startDate = parseTimestamp(session.recording_start_at ?? session.start_time);
    const tick = () => {
      const secs = !startDate ? 0 : (Date.now() - startDate.getTime()) / 1000;
      setLeadIn(secs < 0);
      setElapsed(Math.max(0, Math.floor(secs)));
    };
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [session]);

  const moduleStatuses = (session.modules ?? []).map((id) => {
    const mod = modules[id];
    const health = moduleHealth[id];
    const isRecording = mod?.status === "RECORDING";
    const isOffline = (!mod && !health) || health?.status === "offline" || health?.status === "suspected";
    let dotClass;
    if (isError && (isOffline || !isRecording)) dotClass = "rsw-dot--fault";
    else if (isOffline) dotClass = "rsw-dot--offline";
    else if (isRecording) dotClass = "rsw-dot--recording";
    else dotClass = "rsw-dot--ready";
    return { id, name: mod?.name ?? id, dotClass };
  });

  const faultDate = parseTimestamp(session.error_time);

  return (
    <span className={`rsw-session ${isError ? "rsw-session--error" : hasPastFault ? "rsw-session--recovered" : ""}`}>
      <span className={`rsw-dot ${isError ? "rsw-dot--fault rsw-dot--pulse" : "rsw-dot--recording rsw-dot--pulse"}`} />
      <span className="rsw-session-name">{session.session_name}</span>
      {isError ? (
        <span className="rsw-fault-label">Fault at {formatTime(faultDate)}</span>
      ) : (
        <span className="rsw-elapsed" title={hasPastFault ? `Fault at ${formatTime(faultDate)}` : undefined}>
          {leadIn ? "Starting…" : <>{hasPastFault ? "Recording" : "Without issue"}: {formatElapsed(elapsed)}</>}
          {hasPastFault && <span className="rsw-past-fault"> · fault at {formatTime(faultDate)}</span>}
          {session.timed_stop_at && <Countdown timedStopAt={session.timed_stop_at} />}
        </span>
      )}
      <span className="rsw-modules">
        {moduleStatuses.map(({ id, name, dotClass }) => (
          <span key={id} className="rsw-module-status" title={id}>
            <span className={`rsw-dot ${dotClass}`} />
            <span className="rsw-module-name">{name}</span>
          </span>
        ))}
      </span>
    </span>
  );
}

export default function RecordingStatusWidget() {
  const navigate = useNavigate();
  const { sessionList } = useSessions();
  const { modules } = useModules();
  const { moduleHealth } = useHealth();

  const moduleList = useMemo(() => Object.values(modules), [modules]);

  const visibleSessions = useMemo(
    () => sessionList.filter(s => s.state === "active" || s.state === "error"),
    [sessionList]
  );

  const hasError   = visibleSessions.some(s => s.state === "error");
  const hasActive  = visibleSessions.some(s => s.state === "active");
  const hasPartial = !hasError && visibleSessions.some(s => s.state !== "error" && s.error_time);

  let stateClass, stateLabel, dotVariant;
  if (hasError) {
    stateClass = "hrc--fault";    stateLabel = "Fault";     dotVariant = "fault";
  } else if (hasPartial) {
    stateClass = "hrc--starting"; stateLabel = "Recording"; dotVariant = "starting";
  } else if (hasActive) {
    stateClass = "hrc--recording"; stateLabel = "Recording"; dotVariant = "recording";
  } else {
    // "Idle", not "Ready" — module.status === "READY" is a separate, per-module
    // concept (passed the PTP-sync/disk-space pre-flight checks via "Check
    // Ready"); this state just means no session is active/faulted right now,
    // and reusing the word implied modules were confirmed ready when they
    // might not have been checked at all.
    stateClass = "hrc--ready";   stateLabel = "Idle";      dotVariant = "ready";
  }

  // Break down by whatever module types are actually connected, rather than
  // hardcoding "cameras"/"audio" — a module.type of "ttl" or "sound" is no
  // less worth showing a count for than "camera"/"microphone" are.
  const typeStats = useMemo(() => {
    const byType = new Map();
    for (const m of moduleList) {
      const type = m.type || "unknown";
      if (!byType.has(type)) byType.set(type, []);
      byType.get(type).push(m);
    }
    return [...byType.entries()]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([type, mods]) => {
        const label = type.replace(/_/g, " ");
        const online = mods.filter(m => m.online !== false).length;
        const recording = mods.filter(m => m.status === "RECORDING").length;
        return {
          type,
          text: hasActive ? `${recording}/${mods.length} ${label}` : `${online} ${label}`,
        };
      });
  }, [moduleList, hasActive]);

  return (
    <>
    <StartCountdownModal />
    <div
      className={`recording-status-widget card hrc ${stateClass}`}
      onClick={() => navigate("/recording")}
    >
      <div className="hrc-bar">
        <span className={`hrc-dot hrc-dot--${dotVariant}`} />
        <span className="hrc-name">{document.title}</span>
        <span className={`hrc-state hrc-state--${dotVariant}`}>{stateLabel}</span>

        {visibleSessions.length > 0 && (
          <>
            <span className="hrc-sep">·</span>
            <span className="rsw-sessions-inline">
              {visibleSessions.map((session, i) => (
                <React.Fragment key={session.session_name}>
                  {i > 0 && <span className="rsw-divider" />}
                  <SessionEntry session={session} modules={modules} moduleHealth={moduleHealth} />
                </React.Fragment>
              ))}
            </span>
          </>
        )}

        <span className="hrc-spacer" />
        {typeStats.map(({ type, text }, i) => (
          <React.Fragment key={type}>
            {i > 0 && <span className="hrc-sep">·</span>}
            <span className="hrc-stat">{text}</span>
          </React.Fragment>
        ))}
      </div>
    </div>
    </>
  );
}
