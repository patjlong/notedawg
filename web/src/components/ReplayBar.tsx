/*
 * ReplayBar: compact audio bar for tap-to-replay (Notability-style audio sync).
 * - play/pause, current time / duration, thin gold seek slider
 * - recording picker when the note has more than one recording (newest default)
 * - registers a ReplayControl on controlRef so the editor's replay-tap layer
 *   can seek-and-play from a stroke's tRec
 * The audio source is an authenticated blob turned into an object URL by
 * recordingUrl() in api/client.ts (an <audio> element cannot send the bearer
 * header, and token-in-URL is forbidden by the API contract).
 */
import { useEffect, useRef, useState } from "react";
import type { ChangeEvent, MutableRefObject } from "react";
import { recordingUrl } from "../api/client";
import type { RecordingMeta } from "../types";

export interface ReplayControl {
  /* Seek to tSec (already lead-adjusted by the caller) and start playing. */
  seekPlay(tSec: number): void;
}

interface ReplayBarProps {
  recordings: RecordingMeta[]; /* non-empty, sorted newest first */
  controlRef: MutableRefObject<ReplayControl | null>;
}

function mmss(sec: number): string {
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function pickLabel(r: RecordingMeta): string {
  const when = new Date(r.startedAt).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
  return `${when} (${mmss(r.durationSec)})`;
}

export function ReplayBar({ recordings, controlRef }: ReplayBarProps) {
  const newest = recordings[0];
  const [selectedId, setSelectedId] = useState(newest.id);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [playing, setPlaying] = useState(false);
  const [time, setTime] = useState(0);
  const [duration, setDuration] = useState(newest.durationSec);
  const audioRef = useRef<HTMLAudioElement>(null);
  /* A tap that lands before the audio has metadata is parked here and
     applied on loadedmetadata. */
  const pendingSeekRef = useRef<number | null>(null);

  const meta = recordings.find((r) => r.id === selectedId) ?? newest;

  /* Load the selected recording's blob into the audio element. */
  useEffect(() => {
    const audio = audioRef.current;
    if (!audio) return;
    let stale = false;
    setLoading(true);
    setError(null);
    setPlaying(false);
    setTime(0);
    setDuration(meta.durationSec);
    pendingSeekRef.current = null;
    recordingUrl(selectedId)
      .then((url) => {
        if (stale) return;
        audio.src = url;
        setLoading(false);
      })
      .catch(() => {
        if (stale) return;
        setLoading(false);
        setError("Could not load the recording audio.");
      });
    return () => {
      stale = true;
    };
    // meta.durationSec is derived from selectedId
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId]);

  /* Expose seek-and-play to the replay-tap layer. */
  useEffect(() => {
    controlRef.current = {
      seekPlay(tSec: number) {
        const audio = audioRef.current;
        if (!audio || !audio.src) {
          pendingSeekRef.current = tSec;
          return;
        }
        if (audio.readyState >= 1) {
          audio.currentTime = tSec;
          setTime(tSec);
          void audio.play().catch(() => setError("Playback failed."));
        } else {
          pendingSeekRef.current = tSec;
        }
      },
    };
    return () => {
      controlRef.current = null;
    };
  }, [controlRef]);

  /* Stop playback when the bar unmounts (replay toggled off / note closed);
     removing a media element from the DOM does not pause it by itself. */
  useEffect(() => {
    const audio = audioRef.current;
    return () => audio?.pause();
  }, []);

  const handleLoadedMetadata = () => {
    const audio = audioRef.current;
    if (!audio) return;
    /* MediaRecorder webm blobs often report Infinity; keep the server's
       durationSec in that case. */
    if (Number.isFinite(audio.duration) && audio.duration > 0) {
      setDuration(audio.duration);
    }
    const pending = pendingSeekRef.current;
    if (pending !== null) {
      pendingSeekRef.current = null;
      audio.currentTime = pending;
      setTime(pending);
      void audio.play().catch(() => setError("Playback failed."));
    }
  };

  const togglePlay = () => {
    const audio = audioRef.current;
    if (!audio || loading || error) return;
    if (audio.paused) void audio.play().catch(() => setError("Playback failed."));
    else audio.pause();
  };

  const handleSeekInput = (e: ChangeEvent<HTMLInputElement>) => {
    const audio = audioRef.current;
    const t = Number(e.target.value);
    setTime(t);
    if (audio && audio.readyState >= 1) audio.currentTime = t;
  };

  const max = duration > 0 ? duration : meta.durationSec;

  return (
    <div className="replay-bar">
      <audio
        ref={audioRef}
        preload="auto"
        onTimeUpdate={() => setTime(audioRef.current?.currentTime ?? 0)}
        onLoadedMetadata={handleLoadedMetadata}
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onEnded={() => setPlaying(false)}
        onError={() => {
          setLoading(false);
          setError("Could not play the recording audio.");
        }}
      />
      <button
        className="tool-btn"
        onClick={togglePlay}
        disabled={loading || error !== null}
        title={playing ? "Pause" : "Play"}
      >
        {playing ? "Pause" : "Play"}
      </button>
      <span className="replay-time">
        {mmss(Math.min(time, max))} / {mmss(max)}
      </span>
      <input
        className="replay-seek"
        type="range"
        min={0}
        max={max}
        step={0.1}
        value={Math.min(time, max)}
        onChange={handleSeekInput}
        disabled={loading || error !== null}
        aria-label="Seek within the recording"
      />
      {recordings.length > 1 && (
        <select
          className="replay-pick"
          value={selectedId}
          onChange={(e) => setSelectedId(e.target.value)}
          aria-label="Choose a recording"
        >
          {recordings.map((r) => (
            <option key={r.id} value={r.id}>
              {pickLabel(r)}
            </option>
          ))}
        </select>
      )}
      {loading && <span className="dim replay-status">Loading audio...</span>}
      {error && <span className="replay-error">{error}</span>}
      {!loading && !error && <span className="dim replay-hint">Tap ink to jump</span>}
    </div>
  );
}
