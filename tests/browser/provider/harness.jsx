import React, { useEffect } from "react";
import { createRoot } from "react-dom/client";

import { PlaybackProvider } from "../../../music-ui/src/context/PlaybackContext.jsx";
import { usePlayback } from "../../../music-ui/src/context/usePlayback.js";

function Probe() {
  const playback = usePlayback();

  useEffect(() => {
    window.pedroPlayback = playback;

    return () => {
      if (window.pedroPlayback === playback) {
        window.pedroPlayback = null;
      }
    };
  }, [playback]);

  return (
    <main>
      <h1>Pedro Playback Provider Acceptance</h1>
      <pre id="playback-state">
        {JSON.stringify({
          queue: playback.queue,
          currentIndex: playback.currentIndex,
          currentTrack: playback.currentTrack,
          playing: playback.playing,
          playbackError: playback.playbackError,
          isPreviewing: playback.isPreviewing,
        }, null, 2)}
      </pre>
    </main>
  );
}

createRoot(document.getElementById("root")).render(
  <PlaybackProvider>
    <Probe />
  </PlaybackProvider>
);
