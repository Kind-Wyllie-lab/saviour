import { buildBadge } from "/src/basic/utils/buildState";
import { useNavigate } from "react-router";
import useSessions from "/src/hooks/useSessions";
import "./ModuleList.css";

// Status word and dot colour per module status (the dot used to stay blank
// for anything but READY / RECORDING / WAITING / OFFLINE).
const STATUS = {
  READY: ["Ready", "ready"],
  RECORDING: ["Recording", "recording"],
  WAITING: ["Waiting", "waiting"],
  NOT_READY: ["Not ready", "waiting"],
  OFFLINE: ["Offline", "offline"],
  ERROR: ["Error", "error"],
};
const statusOf = (m) => {
  const raw = String(m.online === false ? "OFFLINE" : m.status || "").toUpperCase();
  const [text, cls] = STATUS[raw] ?? [raw.replace(/_/g, " ").toLowerCase().replace(/^./, (c) => c.toUpperCase()) || "-", "offline"];
  return { raw, text, cls };
};

function ModuleList({ modules }) {
  const navigate = useNavigate();
  // A module in a session that failed shows "Session fault" (as the habitat
  // list did) until that session is cleared.
  const { sessionList } = useSessions();
  const faulted = new Set((sessionList ?? []).filter((x) => x.state === "error")
    .flatMap((x) => x.modules ?? []));
  const statusFor = (m) => (faulted.has(m.id)
    ? { raw: "SESSION_FAULT", text: "Session fault", cls: "error" } : statusOf(m));
  // Full IP is available via tooltip; the column only needs the last octet
  // to tell same-subnet devices apart at a glance.
  const lastOctet = (ip) => {
    if (!ip || typeof ip !== "string") return "-";
    const parts = ip.split(".");
    return parts.length === 4 ? `.${parts[3]}` : ip;
  };

  // Minimised version: just the tag, no "+N commits"/hash suffix — full
  // string is still available via the title tooltip.
  const formatVersion = (v) => {
    if (v == null || typeof v !== "string" || v === "UNKNOWN_VERSION") return "-";
    return v.split("-")[0];
  };

  // Sort modules: grouped ones first (alphabetically by group then name),
  // ungrouped at the end alphabetically.
  const sortedModules = [...modules].sort((a, b) => {
    const ga = a.group || "";
    const gb = b.group || "";
    if (ga !== gb) {
      if (!ga) return 1;
      if (!gb) return -1;
      return ga.localeCompare(gb);
    }
    return (a.name || a.id).localeCompare(b.name || b.id);
  });

  // Track which group labels we've already rendered
  let lastGroup = undefined;
  const online = modules.filter((m) => m.online !== false && m.status !== "OFFLINE").length;

  return (
    <div className="module-list-container card">
      {/* Title row: the count. Fleet actions (reboot all, updates) live on
          the System page. */}
      <div className="module-list-title">
        <span className="module-list-title__name">Modules</span>
        <span className={`module-list-title__count ${online < modules.length ? "is-warn" : ""}`}>
          {online}/{modules.length} online
        </span>
      </div>

      <div className="module-list">
        {/* Header row. No group column: the group headings already say it. */}
        <div className="module-list-header">
          <span>Module</span>
          <span>Status</span>
          <span>IP</span>
          <span>Ver</span>
        </div>

        {sortedModules.map((module) => {
          const group = module.group || "";

          // Emit a group separator row when the group changes
          const showGroupHeader = group !== lastGroup;
          lastGroup = group;

          return (
            <div key={module.id}>
              {showGroupHeader && group && (
                <div className="module-group-header">{group}</div>
              )}
              {showGroupHeader && !group && sortedModules.some(m => m.group) && (
                <div className="module-group-header module-group-header--ungrouped">No group</div>
              )}
              <div className="module-list-item" role="link" tabIndex={0}
                title={`${module.name || module.id} (${module.id}): open its settings`}
                onClick={() => navigate(`/settings#${module.id}`)}
                onKeyDown={(e) => { if (e.key === "Enter") navigate(`/settings#${module.id}`); }}>
                <div className="module-list-item-start">
                  <div className={`status-icon ${statusFor(module).cls}`} />
                  <span>{module.name || module.id}</span>
                </div>
                <span className={`module-status module-status--${statusFor(module).cls}`}
                  title={faulted.has(module.id) ? "In a session that failed: see Recording" : statusFor(module).raw}>
                  {statusFor(module).text}
                </span>
                <span className="module-ip" title={module.ip}>{lastOctet(module.ip)}</span>
                <span className={`module-version${buildBadge(module) ? ` module-version--${buildBadge(module).cls}` : ""}`}
                  title={buildBadge(module) ? `${module.version}\n${buildBadge(module).title}` : module.version}>
                  {formatVersion(module.version)}
                </span>
              </div>
            </div>
          );
        })}
      </div>

    </div>
  );
}

export default ModuleList;
