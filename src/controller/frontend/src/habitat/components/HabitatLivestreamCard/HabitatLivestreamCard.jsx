import React, { useState } from "react";
import FullscreenVideo from "../FullscreenVideo/FullscreenVideo";
import StreamImage from "/src/basic/components/StreamImage/StreamImage";
import { videoFeedUrl } from "/src/basic/utils/streamUrls";
import "./HabitatLivestreamCard.css";

function HabitatLivestreamCard({ module }) {
  const [fullscreen, setFullscreen] = useState(false); // Track fullscreen

  return (
    <>
      <div className="habitat-livestream-card">
        <div className="habitat-stream-video">
          {module.status === "RECORDING" && (
            <div
              className="recording-indicator"
              title="Recording"
            />
          )}
          
          { module.status === "OFFLINE" ? (
            <div className="offline-livestream">
              <p>{module.name} OFFLINE</p>
            </div>
          ) : (
            <>
              <StreamImage
                src={videoFeedUrl(module)}
                alt={`Stream for ${module.name}`}
                onClick={() => setFullscreen(true)}
                title="Open full screen (Save frame is there)"
              />
            </>
          )}

        </div>
      </div>
      {/* Conditional fullscreen overlay */}
      {fullscreen && (
        <FullscreenVideo ip={module.ip} onClose={() => setFullscreen(false)} />
      )}
    </>
  );
}

export default HabitatLivestreamCard;
