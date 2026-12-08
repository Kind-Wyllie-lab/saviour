import React, { useState, useRef } from "react";
import "./HabitatMicrophoneStrip.css";
import SnapshotButton from "/src/basic/components/SnapshotButton/SnapshotButton";
import StreamImage from "/src/basic/components/StreamImage/StreamImage";
import { videoFeedUrl } from "/src/basic/utils/streamUrls";

const RECONNECT_DELAY_MS = 3000;
const STALL_TIMEOUT_MS = 10000;

function MicModuleColumn({ module }) {
  const [streamKey, setStreamKey] = useState(Date.now());
  const stallTimer = useRef(null);
  const reconnectTimer = useRef(null);

  const bump = () => setStreamKey(Date.now());

  const resetStall = () => {
    clearTimeout(stallTimer.current);
    stallTimer.current = setTimeout(bump, STALL_TIMEOUT_MS);
  };

  const handleError = () => {
    clearTimeout(stallTimer.current);
    clearTimeout(reconnectTimer.current);
    reconnectTimer.current = setTimeout(bump, RECONNECT_DELAY_MS);
  };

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
        <>
          <StreamImage
            key={streamKey}
            src={videoFeedUrl(module, { port: 8081, key: streamKey })}
            alt={label}
            onLoad={resetStall}
            onError={handleError}
          />
        </>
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
