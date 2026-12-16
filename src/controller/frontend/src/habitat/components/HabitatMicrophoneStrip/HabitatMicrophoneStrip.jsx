import React from "react";
import "./HabitatMicrophoneStrip.css";
import SnapshotButton from "/src/basic/components/SnapshotButton/SnapshotButton";
import AudioMothTiles from "/src/basic/components/AudioMothTiles/AudioMothTiles";

function MicModuleColumn({ module }) {
  const label = module.name || module.id;

  return (
    <div className="mic-module-col">
      <div className="mic-module-label">
        {label}
        {module.status !== "OFFLINE" && module.ip && (
          <SnapshotButton module={{ ip: module.ip, id: label }} port={8081} label="Save" />
        )}
      </div>
      {module.status === "OFFLINE" ? (
        <div className="mic-module-offline">
          <span className="mic-module-offline-label">OFFLINE</span>
        </div>
      ) : (
        <AudioMothTiles module={module} port={8081} layoutKey="habitat-strip"
          fixedLayout="stacked" height={64} tileWidth={240} />
      )}
      {module.status === "RECORDING" && <span className="mic-rec-dot" />}
    </div>
  );
}

function HabitatMicrophoneStrip({ modules }) {
  const allModules = Array.isArray(modules) ? modules : Object.values(modules ?? {});
  const mics = allModules
    .filter(m => m.type === "microphone")
    .sort((a, b) => (b.name || b.id).localeCompare(a.name || a.id));

  if (!mics.length) return null;

  return (
    <div className="mic-strip">
      {mics.map(m => <MicModuleColumn key={m.id} module={m} />)}
    </div>
  );
}

export default HabitatMicrophoneStrip;
