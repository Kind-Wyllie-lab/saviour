import React, { useState } from "react";
import { captureLivestreamSnapshot } from "/src/basic/utils/snapshot";
import "./SnapshotButton.css";

/**
 * "Save frame" button: saves a still from a module's live preview (the
 * module's /snapshot.jpg -> Blob download, straight to this computer).
 *
 * Deliberately a labelled button with a camera-body icon, placed in a card
 * header or toolbar, never floating over the picture: the old round,
 * hover-revealed, top-right overlay with a corner-bracket icon looked just
 * like Edge's Visual Search button, which uploads the image to Bing. Frames
 * from SAVIOUR must stay on the university network.
 *
 * @param {{ip: string, id?: string, name?: string}} module
 * @param {number} [port] stream port (defaults to 8080, the camera port)
 * @param {string} [label] button text ("Save frame")
 * @param {boolean} [large] bigger variant for fullscreen views
 * @param {string} [className] extra class
 */
function SnapshotButton({ module, port, label = "Save frame", large = false, className = "" }) {
  const [snapping, setSnapping] = useState(false);

  const handleClick = async (e) => {
    e.stopPropagation();          // don't trigger the card's fullscreen click
    if (snapping || !module?.ip) return;
    setSnapping(true);
    try {
      await captureLivestreamSnapshot(module, { port });
    } catch (err) {
      console.error("Livestream snapshot failed:", err);
      window.alert("Could not save a frame — is the stream live?");
    } finally {
      setSnapping(false);
    }
  };

  return (
    <button
      type="button"
      className={`snapshot-button${large ? " snapshot-button--large" : ""} ${className}`.trim()}
      onClick={handleClick}
      disabled={snapping}
      title="Save the current frame to this computer"
    >
      <svg
        className="snapshot-button__icon"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        {/* camera body with viewfinder hump and lens */}
        <path d="M4 7h3l2-3h6l2 3h3a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1z" />
        <circle cx="12" cy="13" r="3.5" />
      </svg>
      <span>{snapping ? "Saving…" : label}</span>
    </button>
  );
}

export default SnapshotButton;
