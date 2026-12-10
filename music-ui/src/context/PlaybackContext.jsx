import {
  createContext,
  useContext,
  useRef,
  useState,
  useEffect,
  useCallback,
} from "react";

const PlaybackContext = createContext(null);

const API_BASE =
  import.meta.env.VITE_API_BASE || "http://127.0.0.1:8000";

const DATABASE_UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

function normalizeTrack(track) {
  if (
    !track ||
    !Number.isSafeInteger(track.id) ||
    track.id <= 0 ||
    typeof track.database_id !== "string" ||
    !DATABASE_UUID.test(track.database_id)
  ) {
    return null;
  }

  return {
    database_id: track.database_id,
    id: track.id,
  };
}

export function sameTrack(left, right) {
  return !!(
    left &&
    right &&
    left.id === right.id &&
    left.database_id === right.database_id
  );
}

function trackUrl(track) {
  const params = new URLSearchParams({
    database_id: track.database_id,
  });

  return `${API_BASE}/audio/${track.id}?${params}`;
}

export function PlaybackProvider({ children }) {
  const audioRef = useRef(null);
  const diagnosticGeneration = useRef(0);

  const [playbackGeneration, setPlaybackGeneration] =
    useState(0);

  const invalidateDiagnostics = useCallback(() => {
    diagnosticGeneration.current += 1;
  }, []);

  const restartPlayback = useCallback(() => {
    invalidateDiagnostics();
    setPlaybackGeneration(generation => generation + 1);
  }, [invalidateDiagnostics]);

  /* ===================== STATE ===================== */

  const [queue, setQueue] = useState([]); // catalog-bound tracks
  const [currentIndex, setCurrentIndex] = useState(-1);
  const currentIndexRef = useRef(-1);

  const updateCurrentIndex = useCallback(index => {
    currentIndexRef.current = index;
    setCurrentIndex(index);
  }, []);
  const [playing, setPlaying] = useState(false);
  const [playbackError, setPlaybackError] = useState(null);

  // preview = true means "do not affect queue navigation"
  const [previewTrack, setPreviewTrack] = useState(null);

  const currentTrack =
    previewTrack ??
    (currentIndex >= 0 ? queue[currentIndex] : null);

  /* ===================== AUDIO LIFECYCLE ===================== */

  const audioUrl = currentTrack ? trackUrl(currentTrack) : null;

  useEffect(() => {
    const audio = audioRef.current;
    if (!audio) return;

    const controller = new AbortController();
    const generation = diagnosticGeneration.current;

    const isCurrent = () =>
      active &&
      !controller.signal.aborted &&
      generation === diagnosticGeneration.current;

    let active = true;
    let diagnosing = false;

    const onError = async () => {
      if (!isCurrent() || !audioUrl || diagnosing) return;

      diagnosing = true;
      audio.pause();
      setPlaying(false);
      setPlaybackError("Audio playback failed.");

      try {
        const response = await fetch(audioUrl, {
          headers: { Range: "bytes=0-0" },
          signal: controller.signal,
          cache: "no-store",
        });

        if (response.ok) {
          await response.body?.cancel();
          return;
        }

        const payload = await response.json();
        if (!isCurrent()) return;

        const detail = payload.detail;

        if (
          response.status === 409 &&
          detail?.code === 909 &&
          detail?.error === "OUT_OF_SCOPE"
        ) {
          setPlaybackError(
            `Exception 909: OUT OF SCOPE — ${
              detail.message || "Catalog identity mismatch."
            }`
          );
        } else {
          setPlaybackError(
            typeof detail === "string"
              ? `Playback error: ${detail}`
              : `Playback error: HTTP ${response.status}`
          );
        }
      } catch {
        // Preserve the generic error when diagnosis is unavailable.
      } finally {
        diagnosing = false;
      }
    };

    audio.pause();
    setPlaybackError(null);

    if (!audioUrl) {
      audio.removeAttribute("src");
      audio.load();
    } else {
      audio.addEventListener("error", onError);
      audio.src = audioUrl;
      audio.load();
    }

    return () => {
      active = false;
      controller.abort();
      audio.removeEventListener("error", onError);
      audio.pause();
    };
  }, [audioUrl, playbackGeneration]);

  useEffect(() => {
    const audio = audioRef.current;
    if (!audio || !audioUrl) return;

    let active = true;
    const generation = diagnosticGeneration.current;

    if (playing) {
      audio.play().catch(error => {
        if (
          !active ||
          generation !== diagnosticGeneration.current ||
          error.name === "AbortError"
        ) return;

        setPlaying(false);
        setPlaybackError(
          previous => previous || "Audio playback failed."
        );
      });
    } else {
      audio.pause();
    }

    return () => {
      active = false;
    };
  }, [audioUrl, playbackGeneration, playing]);

  /* ===================== COMMANDS ===================== */

  const play = useCallback(() => {
    setPlaying(true);
  }, []);

  const pause = useCallback(() => {
    setPlaying(false);
  }, []);

  const playTrack = useCallback(
    (reference, { preview = false } = {}) => {
      const track = normalizeTrack(reference);

      if (!track) {
        invalidateDiagnostics();
        audioRef.current?.pause();
        setPlaying(false);
        setPlaybackError("Playback error: INVALID_TRACK_REFERENCE");
        return;
      }

      setPlaybackError(null);

      if (preview) {
        restartPlayback();
        setPreviewTrack(track);
        setPlaying(true);
        return;
      }

      const index = queue.findIndex(item => sameTrack(item, track));
      if (index !== -1) {
        restartPlayback();
        setPreviewTrack(null);
        updateCurrentIndex(index);
        setPlaying(true);
      }
    },
    [
      queue,
      invalidateDiagnostics,
      restartPlayback,
      updateCurrentIndex,
    ]
  );

  const stopPreview = useCallback(() => {
    if (previewTrack) {
      restartPlayback();
      setPreviewTrack(null);
    }
  }, [previewTrack, restartPlayback]);

  const next = useCallback(() => {
    if (previewTrack) return;

    const index = currentIndexRef.current + 1;

    if (index < queue.length) {
      restartPlayback();
      updateCurrentIndex(index);
    }
  }, [
    queue.length,
    previewTrack,
    restartPlayback,
    updateCurrentIndex,
  ]);

  const prev = useCallback(() => {
    if (previewTrack) return;

    const index = currentIndexRef.current;

    if (index > 0) {
      restartPlayback();
      updateCurrentIndex(index - 1);
    }
  }, [
    previewTrack,
    restartPlayback,
    updateCurrentIndex,
  ]);

  const seekBy = useCallback(seconds => {
    if (!audioRef.current) return;

    audioRef.current.currentTime =
      Math.max(0, audioRef.current.currentTime + seconds);
  }, []);

  /* ===================== QUEUE CONTROL ===================== */

  const setPlaybackQueue = useCallback((references, start = null) => {
    const tracks = Array.isArray(references)
      ? references.map(normalizeTrack)
      : null;

    const startTrack = start == null ? null : normalizeTrack(start);

    if (
      !tracks ||
      tracks.some(track => track === null) ||
      (start != null && !startTrack)
    ) {
      audioRef.current?.pause();
      setPlaying(false);
      invalidateDiagnostics();
      setPlaybackError("Playback error: INVALID_QUEUE_REFERENCE");
      return;
    }

    const index = startTrack
      ? tracks.findIndex(track => sameTrack(track, startTrack))
      : -1;

    if (startTrack && index === -1) {
      audioRef.current?.pause();
      setPlaying(false);
      invalidateDiagnostics();
      setPlaybackError("Playback error: QUEUE_TRACK_NOT_FOUND");
      return;
    }

    restartPlayback();
    setPlaybackError(null);
    setQueue(tracks);
    updateCurrentIndex(index);

    if (index === -1) {
      setPlaying(false);
    }
  }, [
    invalidateDiagnostics,
    restartPlayback,
    updateCurrentIndex,
  ]);

  /* ===================== END OF TRACK ===================== */

  useEffect(() => {
    const audio = audioRef.current;
    if (!audio) return;

    const onEnded = () => {
      if (previewTrack) {
        restartPlayback();
        setPreviewTrack(null);
        setPlaying(false);
      } else {
        next();
      }
    };

    audio.addEventListener("ended", onEnded);
    return () => audio.removeEventListener("ended", onEnded);
  }, [next, previewTrack, restartPlayback]);

  /* ===================== CONTEXT VALUE ===================== */

  const value = {
    // state
    queue,
    currentIndex,
    currentTrack,
    playing,
    playbackError,
    isPreviewing: !!previewTrack,

    // commands
    play,
    pause,
    playTrack,
    stopPreview,
    next,
    prev,
    seekBy,
    setPlaybackQueue,
  };

  return (
    <PlaybackContext.Provider value={value}>
      {children}
      <audio ref={audioRef} preload="metadata" />
    </PlaybackContext.Provider>
  );
}

/* ===================== HOOK ===================== */

export function usePlayback() {
  const ctx = useContext(PlaybackContext);
  if (!ctx) {
    throw new Error("usePlayback must be used inside PlaybackProvider");
  }
  return ctx;
}
