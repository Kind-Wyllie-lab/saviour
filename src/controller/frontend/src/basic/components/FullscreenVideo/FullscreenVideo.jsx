import React, { useEffect } from "react";
import { createPortal } from "react-dom";
import "./FullscreenVideo.css";
import SnapshotButton from "../SnapshotButton/SnapshotButton";
import StreamImage from "/src/basic/components/StreamImage/StreamImage";
import { videoFeedUrl } from "/src/basic/utils/streamUrls";

function FullscreenVideo({ ip, port = 8080, onClose }) {
  // Handle ESC key to close fullscreen
  useEffect(() => {
    const handleKeyDown = (e) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [onClose]);

  // Into <body>, so no card's stacking context (a dashboard tile, the
  // AudioMoth meter chips above it) can draw over the fullscreen view.
  return createPortal(
    <div className="fullscreen-overlay">
      <div className="video-panel">
        {/* Video fills the overlay */}
        <StreamImage
          src={videoFeedUrl(ip, { port })}
          alt="Fullscreen camera stream"
          className="fullscreen-video"
        />
        {ip && (
          <SnapshotButton
            module={{ ip }}
            port={port}
            large
            className="fullscreen-snapshot-button"
          />
        )}
        {/* Close button in top-right corner */}
        <button className="fullscreen-close-btn" onClick={onClose}>
          ✕
        </button>
      </div>
    </div>,
    document.body,
  );
}

export default FullscreenVideo;
