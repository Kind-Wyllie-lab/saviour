import { Link } from "react-router";
import useHealth from "/src/hooks/useHealth";
import useModules from "/src/hooks/useModules";
import "./DashboardCards.css";

// Sync: each module's PTP offset from the controller (ptp4l, from its
// heartbeat) as a bar on a log scale, worst first, with marks at 1 µs
// (warn) and 10 µs (bad), the same thresholds as the Health card. Detail
// (history, framesync) is on the System page's Sync tab.

const LO = 10;       // ns at the bar's left end
const HI = 100000;   // ns at the right end (100 µs)
const frac = (ns) => Math.max(0, Math.min(1, Math.log10(Math.max(LO, ns) / LO) / Math.log10(HI / LO)));
const cls = (ns) => (ns >= 10000 ? "is-bad" : ns >= 1000 ? "is-warn" : "");
const fmt = (ns) => (Math.abs(ns) >= 1000 ? `${(ns / 1000).toFixed(1)} µs` : `${Math.round(ns)} ns`);

export default function SyncCard() {
  const { moduleHealth } = useHealth();
  const { modules } = useModules();
  const rows = Object.entries(moduleHealth)
    .map(([id, h]) => ({
      id,
      name: modules[id]?.name ?? id,
      off: h.status === "offline",
      ns: h.ptp4l_offset_ns != null ? Math.abs(Number(h.ptp4l_offset_ns)) : null,
    }))
    .sort((a, b) => (a.off - b.off) || ((b.ns ?? -1) - (a.ns ?? -1)));
  const worst = rows.find((r) => !r.off && r.ns != null);

  return (
    <div className="dcard card">
      <div className="dcard__head">
        <span className="dcard__title">Sync</span>
        {worst && <span className={cls(worst.ns) || "is-ok"}>worst {fmt(worst.ns)}</span>}
        <Link to="/system" className="dcard__link" title="System page: Sync tab for history and framesync">System →</Link>
      </div>
      {rows.length === 0 ? (
        <p className="dcard__empty">No module heartbeats yet.</p>
      ) : (
        <>
          <div className="dcard-sync__rows">
            {rows.map((r) => (
              <FragmentRow key={r.id} r={r} />
            ))}
          </div>
          <div className="dcard-sync__scale" style={{ marginLeft: "auto" }}>
            <span>10 ns</span><span>1 µs</span><span>100 µs</span>
          </div>
        </>
      )}
    </div>
  );
}

function FragmentRow({ r }) {
  return (
    <>
      <span className="dcard-sync__name" title={r.id}>{r.name}</span>
      <span className="dcard-sync__track" title="PTP offset from the controller (log scale)">
        {!r.off && r.ns != null && (
          <span className={`dcard-sync__bar ${cls(r.ns)}`} style={{ width: `${Math.max(2, frac(r.ns) * 100)}%` }} />
        )}
        <span className="dcard-sync__mark" style={{ left: `${frac(1000) * 100}%` }} />
        <span className="dcard-sync__mark" style={{ left: `${frac(10000) * 100}%` }} />
      </span>
      <span className={`dcard-sync__val ${r.off ? "is-muted" : cls(r.ns ?? 0)}`}>
        {r.off ? "offline" : r.ns == null ? "-" : fmt(r.ns)}
      </span>
    </>
  );
}
