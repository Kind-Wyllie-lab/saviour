import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router";
import useSessions from "/src/hooks/useSessions";
import useModules from "/src/hooks/useModules";
import { parseStamp } from "/src/basic/utils/time";
import "./DashboardCards.css";

// Session timer: the recording session's elapsed time in big digits (they
// grow with the card, to read from across the room), its name, time left,
// and a dot per module. Idle: the last session and how long ago it stopped.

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

export default function SessionTimerCard() {
  const navigate = useNavigate();
  const { sessionList } = useSessions();
  const { modules } = useModules();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(t);
  }, []);

  const live = useMemo(() => sessionList
    .filter((s) => s.state === "active" || s.state === "error")
    .sort((a, b) => (parseStamp(b.recording_start_at ?? b.start_time)?.getTime() ?? 0)
      - (parseStamp(a.recording_start_at ?? a.start_time)?.getTime() ?? 0)), [sessionList]);
  const session = live[0] ?? null;
  const last = useMemo(() => sessionList
    .filter((s) => s.state === "stopped")
    .sort((a, b) => (b.stopped_epoch ?? 0) - (a.stopped_epoch ?? 0))[0] ?? null, [sessionList]);

  if (!session) {
    return (
      <div className="dcard dcard-session card" onClick={() => navigate("/recording")} title="Open Recording">
        <div className="dcard__head"><span className="dcard__title">Session</span></div>
        <div className="dcard-session__time is-idle">Idle</div>
        <div className="dcard-session__meta is-muted">
          {last ? <>Last: {last.session_name}{last.stopped_epoch ? ` · stopped ${ago(now / 1000 - last.stopped_epoch)}` : ""}</>
            : "No sessions yet"}
        </div>
      </div>
    );
  }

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

  return (
    <div className="dcard dcard-session card" onClick={() => navigate("/recording")} title="Open Recording">
      <div className="dcard__head">
        <span className="dcard__title">Session</span>
        <span className={fault ? "is-bad" : recovered ? "is-warn" : "is-ok"}>
          {fault ? "Fault" : elapsed < 0 ? "Starting" : recovered ? "Recording (recovered)" : "Recording"}
        </span>
        {live.length > 1 && <span className="dcard__sub">+{live.length - 1} more</span>}
      </div>
      <div className={`dcard-session__time ${fault ? "is-bad" : ""}`}>
        {elapsed < 0 ? `-${hms(-elapsed)}` : hms(elapsed)}
      </div>
      <div className="dcard-session__meta">
        <span className="dcard__sub" title={session.session_name}>{session.session_name}</span>
        {left != null && <span className={left < 60 ? "is-warn" : "is-muted"}>{left > 0 ? `${hms(left)} left` : "ending…"}</span>}
        <span className={recording < dots.length ? "is-warn" : "is-muted"}>{recording}/{dots.length} recording</span>
      </div>
      {dots.length > 0 && dots.length <= 12 && (
        <div className="dcard-session__dots" style={{ marginTop: 4 }}>
          {dots.map((d) => (
            <span key={d.id} title={d.id}><span className={`dcard-dot ${d.cls}`} />{d.name}</span>
          ))}
        </div>
      )}
    </div>
  );
}
