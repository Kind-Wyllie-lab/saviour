import { useState } from "react";
import { createPortal } from "react-dom";
import useModules from "/src/hooks/useModules";
import HabitatLiveMap from "../HabitatLiveMap/HabitatLiveMap";
import HabitatLightingWidget from "../HabitatLightingWidget/HabitatLightingWidget";
import PlacementPanel from "../PlacementPanel/PlacementPanel";
import "./HabitatDashboardCards.css";

// The habitat dashboard cards (registered in src/habitat/dashboardCards.jsx).
// Every box's camera, gate reads and AudioMoth level on the habitat layout;
// Placement (which camera / AudioMoth is in which box) opens in a drawer
// beside it, so the map stays in view to check against.
export function LiveMapCard() {
  const { modules } = useModules();
  const [placing, setPlacing] = useState(false);
  return (
    <div className="hab-map-card card">
      <div className="dcard__head hab-map-card__head">
        <span className="dcard__title">Habitat map</span>
      </div>
      <div className="hab-map-card__map">
        <HabitatLiveMap modules={modules} placing={placing} onPlacement={() => setPlacing((p) => !p)} />
      </div>
      {placing && createPortal(
        <div className="hab-placement-drawer" role="dialog" aria-label="Placement">
          <PlacementPanel modules={modules} onClose={() => setPlacing(false)} />
        </div>,
        document.body,
      )}
    </div>
  );
}

export function LightingCard() {
  const { modules } = useModules();
  return <div className="hab-lighting-card"><HabitatLightingWidget modules={modules} /></div>;
}
