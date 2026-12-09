import React, { useEffect } from "react";
import socket from "/src/socket";
import usePersistedState from "/src/hooks/usePersistedState";
import "./SessionName.css";

const DEFAULT_METADATA = {
  experimenter: "",
  experiment: "Not Set",
  rat_id: "",
  strain: "",
  batch: "",
  stage: "",
  trial: "",
};

function SessionName({ stageOverride }) {
  // Seeded from sessionStorage (not just blank defaults) so navigating away
  // and back shows the last-known values immediately, without waiting on
  // (or depending on) a round trip to the server, which is the source of
  // truth but not the only thing keeping this form from looking cleared.
  const [metadata, setMetadata] = usePersistedState("saviour_experiment_metadata", DEFAULT_METADATA);

  // When an external stage is provided (e.g. loom stage toggle), keep the
  // metadata in sync and emit the update so the server recomputes experiment_name.
  useEffect(() => {
    if (stageOverride === undefined) return;
    setMetadata((prev) => {
      if (prev.stage === stageOverride) return prev;
      const updated = { ...prev, stage: stageOverride };
      socket.emit("update_experiment_metadata", updated);
      return updated;
    });
    // Keyed on stageOverride only; setMetadata takes an updater function.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stageOverride]);

  useEffect(() => {
    socket.emit("get_experiment_metadata");

    const handleResponse = (data) => {
      // Over the defaults: a reply missing a field must not leave its input
      // with value={undefined} (controlled -> uncontrolled).
      if (data.status === "success") setMetadata({ ...DEFAULT_METADATA, ...data.metadata });
    };

    socket.on("experiment_metadata_response", handleResponse);
    socket.on("experiment_metadata_updated", handleResponse);

    return () => {
      socket.off("experiment_metadata_response", handleResponse);
      socket.off("experiment_metadata_updated", handleResponse);
    };
    // Subscribe once on mount; the handler only calls setMetadata.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleChange = (field, value) => {
    const updated = { ...metadata, [field]: value };
    setMetadata(updated);
    socket.emit("update_experiment_metadata", updated);
  };

  return (
    <div className="experiment-metadata-container">
      <div className="metadata-form-row">
        <label htmlFor="experiment">Experiment</label>
        <input id="experiment" value={metadata.experiment} onChange={(e) => handleChange("experiment", e.target.value)} />
      </div>
      <div className="metadata-form-row">
        <label htmlFor="rat-id">Rat ID</label>
        <input id="rat-id" value={metadata.rat_id} onChange={(e) => handleChange("rat_id", e.target.value)} />
      </div>
      <div className="metadata-form-row">
        <label htmlFor="strain">Strain</label>
        <input id="strain" value={metadata.strain} onChange={(e) => handleChange("strain", e.target.value)} />
      </div>
      <div className="metadata-form-row">
        <label htmlFor="batch">Batch</label>
        <input id="batch" value={metadata.batch} onChange={(e) => handleChange("batch", e.target.value)} />
      </div>
      <div className="metadata-form-row">
        <label htmlFor="stage">Stage</label>
        {stageOverride !== undefined ? (
          <span className="metadata-locked-value">{stageOverride}</span>
        ) : (
          <select id="stage" value={metadata.stage} onChange={(e) => handleChange("stage", e.target.value)}>
            <option value=""></option>
            <option value="habituation">habituation</option>
            <option value="training">training</option>
            <option value="testing">testing</option>
            <option value="probe">probe</option>
            <option value="conflict">conflict</option>
          </select>
        )}
      </div>
      <div className="metadata-form-row">
        <label htmlFor="trial">Trial</label>
        <input id="trial" value={metadata.trial} onChange={(e) => handleChange("trial", e.target.value)} />
      </div>
      <div className="metadata-form-row">
        <label htmlFor="experimenter">Researcher</label>
        <input id="experimenter" value={metadata.experimenter} onChange={(e) => handleChange("experimenter", e.target.value)} placeholder="Your name" />
      </div>
    </div>
  );
}

export default SessionName;
