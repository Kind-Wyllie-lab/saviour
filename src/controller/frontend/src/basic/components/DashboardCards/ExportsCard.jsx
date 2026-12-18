import { Link } from "react-router";
import useExportQueue from "/src/hooks/useExportQueue";
import useModules from "/src/hooks/useModules";
import "./DashboardCards.css";

// Exports: what is copying to the share now (per module: bytes and files,
// the current file) and what waits, from the controller's export queue.

const gb = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.round((b || 0) / 1e6)} MB`);

export default function ExportsCard() {
  const q = useExportQueue();
  const { modules } = useModules();
  const name = (id) => modules[id]?.name ?? id;
  const active = q?.active ?? [];
  const queued = [...(q?.queued ?? []), ...(q?.rerun ?? [])];

  return (
    <div className="dcard card">
      <div className="dcard__head">
        <span className="dcard__title">Exports</span>
        <span className={active.length ? "is-ok" : "is-muted"}>
          {active.length ? `${active.length} copying` : "idle"}{queued.length ? ` · ${queued.length} waiting` : ""}
        </span>
        <Link to="/storage" className="dcard__link">Storage →</Link>
      </div>
      {!q ? <p className="dcard__empty">Waiting for the controller…</p>
        : !active.length && !queued.length ? <p className="dcard__empty">Nothing to copy: every module's files are on the share.</p>
        : null}
      {active.map((e) => {
        const p = e.progress ?? {};
        const pct = p.bytes_total ? (100 * (p.bytes_done ?? 0)) / p.bytes_total : 0;
        return (
          <div key={`${e.module_id}:${e.export_path}`} className="dcard-exp__item" title={e.export_path}>
            <div className="dcard-exp__line">
              <span className="dcard-exp__name">{name(e.module_id)}</span>
              <span className="dcard-exp__nums">
                {p.bytes_total ? `${gb(p.bytes_done)} / ${gb(p.bytes_total)}` : "starting"}
                {p.files_total ? ` · ${p.files_done}/${p.files_total} files` : ""}
                {e.attempt > 1 ? ` · try ${e.attempt}` : ""}
              </span>
            </div>
            <div className="dcard-exp__track"><div className="dcard-exp__fill" style={{ width: `${pct}%` }} /></div>
            {p.current_file && <div className="dcard-exp__file">{p.current_file}</div>}
          </div>
        );
      })}
      {queued.length > 0 && (
        <div className="dcard-exp__queued">
          Waiting: {queued.map((e) => name(e.module_id)).join(", ")}
        </div>
      )}
    </div>
  );
}
