/*
 * Recording UI per docs/MODULE-CONTRACT.md:
 * - record button rendered only when class.recordingAllowed and not lockedOff
 * - elapsed timer + stop while recording
 * - red banner + beep on the recorder's "failed" watchdog event
 * - on "stopped": POST the blob (query params per API-CONTRACT), retry up to
 *   3x with backoff; on final failure park the blob in idb "pendingUploads"
 *   and show a persistent amber chip that retries on launch/online/tap
 * - a server 403 is surfaced as a toast, never silently dropped
 *
 * v1.4 live mode: start tries POST /api/live/start first; on success the
 * session records through LiveLectureRecorder (a dual-recorder wrapper that
 * cycles ~45s standalone segments for live transcription WHILE a second
 * continuous recorder produces the normal full blob), a gold-pulsing "Live"
 * button opens LiveNotesView, and stop sends the continuous blob through the
 * EXISTING upload path unchanged before POSTing live/stop. If live/start
 * 403s or fails at all, the plain LectureRecorder runs exactly as before -
 * live is enhancement, never a blocker. A "degraded" event (segment uploads
 * failing; recording unaffected) turns the Live button amber.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { LectureRecorder } from "../audio/recorder";
import { clearLivePersisted, LiveLectureRecorder } from "../audio/liveRecorder";
import type { LiveRecorderEvent } from "../audio/liveRecorder";
import { api } from "../api/client";
import { db } from "../store/db";
import { useApp } from "../state/appState";
import type { ClassInfo, Note } from "../types";

interface PendingUpload {
  id: string;
  noteId: string;
  classId: string;
  mime: string;
  durationSec: number;
  startedAt: number;
  blob: Blob;
}

const RETRIES = 3;
const BACKOFF_MS = [1000, 3000, 9000];

function beep(): void {
  try {
    const ctx = new AudioContext();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.frequency.value = 880;
    gain.gain.value = 0.15;
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    setTimeout(() => {
      osc.stop();
      void ctx.close();
    }, 450);
  } catch (err) {
    console.error("[record] beep failed", err);
  }
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

interface RecordBarProps {
  /** When PUP may run here, this control IS PUP: starting it starts the
      recording, because PUP listening to a lecture IS recording a lecture.
      Where PUP cannot run, it stays a plain Record button so the
      ability to record is not lost with it. */
  pupAllowed?: boolean;
  pupCount?: number;
  onOpenPup?: () => void;
  note: Note;
  cls: ClassInfo;
}

export function RecordBar({
  note,
  cls,
  pupAllowed = false,
  pupCount = 0,
  onOpenPup,
}: RecordBarProps) {
  const [recording, setRecording] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [failure, setFailure] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [pendingCount, setPendingCount] = useState(0);
  /* v1.4: the active live session (null = plain recorder / not recording),
     mirrored in a ref so event callbacks see the current value. */
  const [live, setLive] = useState<{ liveId: string; startedAt: number } | null>(null);
  const [degraded, setDegraded] = useState(false);
  const liveRef = useRef<{ liveId: string } | null>(null);
  const recRef = useRef<LectureRecorder | LiveLectureRecorder | null>(null);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(null), 6000);
  }, []);

  const refreshPending = useCallback(async () => {
    const d = await db;
    setPendingCount(await d.count("pendingUploads"));
  }, []);

  /* One upload attempt; returns "ok" | "forbidden" | "failed". */
  const tryUpload = useCallback(
    async (p: PendingUpload): Promise<"ok" | "forbidden" | "failed"> => {
      try {
        const res = await api.uploadRecording(
          p.noteId,
          {
            classId: p.classId,
            mime: p.mime,
            durationSec: p.durationSec,
            source: "ipad",
            startedAt: p.startedAt,
          },
          p.blob
        );
        if (res.ok) return "ok";
        if (res.status === 403) return "forbidden";
        console.error(`[record] upload got HTTP ${res.status}`);
        return "failed";
      } catch (err) {
        console.error("[record] upload network failure", err);
        return "failed";
      }
    },
    []
  );

  const clearRecChunks = useCallback(async () => {
    /* Only one recording runs at a time, so once an upload lands the crash
       safety chunks are no longer needed. */
    try {
      const d = await db;
      await d.clear("recchunks");
    } catch (err) {
      console.error("[record] recchunks cleanup failed", err);
    }
    /* Same reasoning for the live recorder's store (full chunk list + cycled
       segments): the contract keeps segments in idb until the final
       full-recording upload succeeds, which is exactly now. */
    try {
      await clearLivePersisted();
    } catch (err) {
      console.error("[record] live store cleanup failed", err);
    }
  }, []);

  const uploadStopped = useCallback(
    async (blob: Blob, mime: string, durationSec: number, startedAt: number) => {
      setUploading(true);
      const pending: PendingUpload = {
        id: crypto.randomUUID(),
        noteId: note.id,
        classId: cls.id,
        mime,
        durationSec,
        startedAt,
        blob,
      };
      try {
        /* Park the blob BEFORE trying the network so the audio is never
           memory-only; deleted again once the server confirms with a 2xx. */
        const d = await db;
        await d.put("pendingUploads", pending);
        for (let attempt = 0; attempt < RETRIES; attempt++) {
          const outcome = await tryUpload(pending);
          if (outcome === "ok") {
            await d.delete("pendingUploads", pending.id);
            await clearRecChunks();
            await refreshPending();
            showToast("Recording uploaded");
            return;
          }
          if (outcome === "forbidden") {
            showToast("Server refused the recording (403): recording is not allowed for this class. Audio kept on device.");
            break;
          }
          if (attempt < RETRIES - 1) await sleep(BACKOFF_MS[attempt]);
        }
        /* Final failure: blob stays parked, surface the amber chip. */
        await refreshPending();
      } finally {
        setUploading(false);
      }
    },
    [note.id, cls.id, tryUpload, clearRecChunks, showToast, refreshPending]
  );

  const retryPending = useCallback(async () => {
    const d = await db;
    const items = (await d.getAll("pendingUploads")) as PendingUpload[];
    for (const p of items) {
      const outcome = await tryUpload(p);
      if (outcome === "ok") {
        await d.delete("pendingUploads", p.id);
      } else if (outcome === "forbidden") {
        showToast("Server still refuses a stored recording (403). Audio kept on device.");
      }
    }
    await refreshPending();
  }, [tryUpload, showToast, refreshPending]);

  /* Retry parked uploads on mount (next launch) and when we come online. */
  useEffect(() => {
    void retryPending();
    const onOnline = () => void retryPending();
    window.addEventListener("online", onOnline);
    return () => window.removeEventListener("online", onOnline);
  }, [retryPending]);

  /* Stop cleanly if the editor unmounts mid-recording. */
  useEffect(() => {
    return () => {
      recRef.current?.stop();
      useApp.getState().setRec(null);
    };
  }, []);

  /* Handles both recorders: LiveRecorderEvent is RecorderEvent plus the
     live-only "degraded" flag, so the plain LectureRecorder fits too. */
  const handleEvent = useCallback(
    (e: LiveRecorderEvent) => {
      if (e.type === "degraded") {
        setDegraded(e.degraded);
      } else if (e.type === "tick") {
        setElapsed(e.elapsedSec);
        useApp.getState().setRec(e.elapsedSec);
      } else if (e.type === "failed") {
        beep();
        setFailure(e.reason);
        setRecording(false);
        useApp.getState().setRec(null);
        /* A failed live session is closed server-side so the Library LIVE
           pill does not linger; the worker keeps whatever chunks landed. */
        const l = liveRef.current;
        liveRef.current = null;
        setLive(null);
        setDegraded(false);
        if (l) void api.liveStop(l.liveId).catch(() => {});
      } else {
        /* stopped: the continuous blob rides the EXISTING upload path
           unchanged; live/stop follows once that path has run its course. */
        setRecording(false);
        useApp.getState().setRec(null);
        const l = liveRef.current;
        liveRef.current = null;
        setLive(null);
        setDegraded(false);
        void uploadStopped(e.blob, e.mime, e.durationSec, e.startedAt).finally(() => {
          if (l) {
            void api
              .liveStop(l.liveId)
              .catch((err) => console.error("[record] live stop failed", err));
          }
        });
      }
    },
    [uploadStopped]
  );

  const start = useCallback(async () => {
    setFailure(null);
    try {
      /* Live is enhancement, never a blocker: any live/start failure (403
         recording gate, pre-v1.4 server, offline) means the plain recorder
         runs exactly as before. */
      let liveId: string | null = null;
      try {
        const res = await api.liveStart(note.id, cls.id);
        liveId = res.liveId;
      } catch (err) {
        console.warn("[record] live start unavailable, plain recording", err);
      }

      let rec: LectureRecorder | LiveLectureRecorder;
      if (liveId) {
        const id = liveId;
        rec = new LiveLectureRecorder({
          onEvent: handleEvent,
          uploadChunk: (seq, blob, mime) => api.liveChunk(id, seq, blob, mime),
        });
      } else {
        rec = new LectureRecorder(handleEvent);
      }
      recRef.current = rec;
      await rec.start();
      if (rec.elapsedSec === null) {
        /* start() failed (mic denied, unsupported...) and already emitted
           the "failed" banner; do not flip the UI into recording state, and
           close the never-used live session. */
        recRef.current = null;
        if (liveId) void api.liveStop(liveId).catch(() => {});
        return;
      }
      if (liveId && rec instanceof LiveLectureRecorder) {
        const startedAt = rec.startedAtMs ?? Date.now();
        liveRef.current = { liveId };
        setLive({ liveId, startedAt });
        setDegraded(false);
      }
      setElapsed(0);
      setRecording(true);
      useApp.getState().setRec(0);
    } catch (err) {
      recRef.current = null;
      showToast(
        "Could not start recording: " +
          (err instanceof Error ? err.message : String(err))
      );
    }
  }, [handleEvent, showToast, note.id, cls.id]);

  const stop = useCallback(() => {
    recRef.current?.stop();
    recRef.current = null;
  }, []);

  const mmss = (sec: number) => {
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s.toString().padStart(2, "0")}`;
  };

  const canRecord = cls.recordingAllowed && !cls.lockedOff;

  return (
    <div className="record-area">
      {failure && (
        <div className="record-banner" role="alert">
          <strong>Recording failed:</strong> {failure}
          <button className="btn small" onClick={() => setFailure(null)}>
            Dismiss
          </button>
        </div>
      )}
      {toast && <div className="record-toast">{toast}</div>}
      {/* The Record control ALWAYS renders (crucial: it must be easy to find).
          Three states: ready (rust, starts recording), off (recording not yet
          allowed for this class - tapping explains how to enable it), banned
          (class recording restriction - tapping says so). Policy enforcement is
          unchanged; only discoverability improved. */}
      {!recording && (
        <button
          className={
            "record-cta" +
            (canRecord ? "" : cls.lockedOff ? " banned" : " off")
          }
          onClick={() => {
            if (uploading) return;
            if (canRecord) {
              void start();
              /* One button, one intention: "start PUP" means start listening,
                 and the panel opens so the first proposal is not a surprise. */
              if (pupAllowed) onOpenPup?.();
            } else if (cls.lockedOff) {
              showToast(
                "Recording is banned in this class by the syllabus - the button stays off."
              );
            } else {
              showToast(
                "Recording is off for this class. Once the professor's written OK is in, flip it on in Settings."
              );
            }
          }}
          aria-disabled={!canRecord || uploading}
          title={
            canRecord
              ? "Record lecture audio"
              : cls.lockedOff
                ? "Recording is banned in this class by the syllabus"
                : "Recording is off for this class - enable it in Settings after written permission"
          }
        >
          <span className="rec-cta-dot" aria-hidden="true" />
          {uploading ? "Uploading..." : pupAllowed && canRecord ? "PUP" : "Record"}
        </button>
      )}
      {recording && (
        <div className="record-live">
          <span className="rec-dot" />
          {mmss(elapsed)}
          {pupAllowed && (
            <button
              className={"tool-btn pup-inline" + (pupCount ? " has" : "")}
              onClick={() => onOpenPup?.()}
              title="What PUP has heard so far"
            >
              PUP{pupCount > 0 ? ` ${pupCount}` : ""}
            </button>
          )}
          {live && (
            <button
              className={"tool-btn live-btn" + (degraded ? " degraded" : "")}
              onClick={() =>
                useApp.getState().openLiveView(live.liveId, cls.id, live.startedAt)
              }
              title={
                degraded
                  ? "Live uploads are catching up - the recording is safe on this device"
                  : "Open the live lecture notes"
              }
            >
              Live
            </button>
          )}
          <button className="tool-btn stop" onClick={stop} title="Stop recording">
            Stop
          </button>
        </div>
      )}
      {pendingCount > 0 && (
        <button
          className="pending-chip"
          onClick={() => void retryPending()}
          title="Recordings waiting to upload; tap to retry"
        >
          {pendingCount} recording{pendingCount > 1 ? "s" : ""} waiting, tap to retry
        </button>
      )}
    </div>
  );
}
