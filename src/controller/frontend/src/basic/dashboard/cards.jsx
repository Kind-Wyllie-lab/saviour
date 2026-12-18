import HealthSummaryWidget from "/src/basic/components/HealthSummaryWidget/HealthSummaryWidget";
import ModuleList from "/src/basic/components/ModuleList/ModuleList";
import ProtocolPlaybackWidget from "/src/basic/components/ProtocolPlaybackWidget/ProtocolPlaybackWidget";
import SessionTimerCard from "/src/basic/components/DashboardCards/SessionTimerCard";
import SyncCard from "/src/basic/components/DashboardCards/SyncCard";
import ExportsCard from "/src/basic/components/DashboardCards/ExportsCard";

export const isSoundModule = (m) => String(m?.type ?? "").includes("sound");
export const runsProtocols = (modules) =>
  modules.some((m) => isSoundModule(m) || String(m?.type ?? "").includes("ttl"));

// The shared dashboard cards (every variant). Each entry:
//   type       the card type (must be in src/shared/dashboard_cards.json,
//              which also gives its label in "+ Add card")
//   Component  rendered with { moduleList, modules } (modules = the view's
//              group's modules, else all)
//   inDefault  ({ moduleList }) => bool: on the Default layout
//   offer      ({ moduleList }) => bool: in "+ Add card" (default: always)
//   place      "column" (status column, content-sized; default) or "main"
//              (packed with the streams at `shape` = width / height)
// A variant adds its own in src/<variant>/dashboardCards.jsx.
export const BASE_CARDS = [
  { type: "session", Component: SessionTimerCard, inDefault: () => true },
  { type: "health", Component: HealthSummaryWidget, inDefault: () => true },
  {
    type: "module-list",
    Component: ({ modules }) => <ModuleList modules={modules} />,
    inDefault: () => true,
  },
  {
    type: "protocol",
    Component: ProtocolPlaybackWidget,
    inDefault: ({ moduleList }) => runsProtocols(moduleList),
  },
  { type: "sync", Component: SyncCard },
  { type: "exports", Component: ExportsCard },
];
