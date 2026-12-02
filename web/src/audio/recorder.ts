// NoteDawg lecture recorder. Pure TypeScript, no React.
// Captures mic audio with MediaRecorder in 30-second timeslices, mirrors the
// chunk list into a small standalone IndexedDB database ("notedawg-rec") so a
// crash loses at most 30 seconds, holds a screen wake lock while recording,
// and runs a watchdog that reports a dead recorder instead of failing silent.

export type RecorderEvent =
  | { type: "tick"; elapsedSec: number }
  | { type: "failed"; reason: string }    // watchdog fired - UI shows red banner + beep
  | { type: "stopped"; blob: Blob; mime: string; durationSec: number; startedAt: number };

const MIME_PREFERENCE = ["audio/mp4", "audio/webm;codecs=opus", "audio/webm", ""];
const TIMESLICE_MS = 30_000;
const TICK_MS = 1_000;
const WATCHDOG_MS = 5_000;

// This module deliberately owns its own tiny database instead of touching the
// app's "notedawg" database, so it stays decoupled from store/db.ts.
const REC_DB_NAME = "notedawg-rec";
const REC_STORE = "chunks";

// Minimal local wake lock typings: they keep this file compiling on TypeScript
// dom libs that predate the Screen Wake Lock API while staying compatible with
// libs that include it.
interface WakeLockSentinelLike {
  release(): Promise<void>;
}
type WakeLockNavigator = Navigator & {
  wakeLock?: { request(type: "screen"): Promise<WakeLockSentinelLike> };
};

export class LectureRecorder {
  private readonly onEvent: (e: RecorderEvent) => void;

  private recorder: MediaRecorder | null = null;
  private stream: MediaStream | null = null;
  private chunks: Blob[] = [];
  private mime = "";
  private sessionId = "";
  private startedAt = 0;
  private finalDurationSec = 0;

  private active = false;
  private stopping = false;
  private failedEmitted = false;
  private wasHidden = false;

  private tickTimer: number | null = null;
  private watchdogTimer: number | null = null;
  private wakeLock: WakeLockSentinelLike | null = null;
  private dbPromise: Promise<IDBDatabase> | null = null;

  constructor(onEvent: (e: RecorderEvent) => void) {
    this.onEvent = onEvent;
  }

  get elapsedSec(): number | null {
    if (!this.active) return null;
    return this.elapsedNow();
  }

  async start(): Promise<void> {
    if (this.active) return;
    this.failedEmitted = false;

    if (typeof MediaRecorder === "undefined") {
      this.emitFailed("recorder-unsupported");
      return;
    }
    const md: MediaDevices | undefined = navigator.mediaDevices;
    if (!md || typeof md.getUserMedia !== "function") {
      this.emitFailed("mic-unavailable");
      return;
    }

    let stream: MediaStream;
    try {
      stream = await md.getUserMedia({
        audio: { echoCancellation: false, noiseSuppression: false },
      });
    } catch (err) {
      const name = err instanceof Error ? err.name : "";
      this.emitFailed(name === "NotAllowedError" ? "mic-permission" : name || "mic-error");
      return;
    }

    const preferred =
      MIME_PREFERENCE.find((t) => t === "" || MediaRecorder.isTypeSupported(t)) ?? "";

    let recorder: MediaRecorder;
    try {
      recorder = preferred
        ? new MediaRecorder(stream, { mimeType: preferred })
        : new MediaRecorder(stream);
    } catch {
      stream.getTracks().forEach((t) => t.stop());
      this.emitFailed("recorder-unsupported");
      return;
    }

    this.stream = stream;
    this.recorder = recorder;
    this.chunks = [];
    this.sessionId = `rec-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    this.mime = recorder.mimeType || preferred || "audio/webm";
    this.startedAt = Date.now();
    this.finalDurationSec = 0;
    this.active = true;
    this.stopping = false;
    this.wasHidden = false;

    recorder.ondataavailable = (e: BlobEvent) => {
      if (e.data && e.data.size > 0) {
        this.chunks.push(e.data);
        void this.persistChunks();
      }
    };
    recorder.onerror = () => this.emitFailed("recorder-error");
    recorder.onstop = () => this.finalize();

    const track = stream.getAudioTracks()[0];
    if (track) track.addEventListener("ended", this.onTrackEnded);

    document.addEventListener("visibilitychange", this.onVisibility);
    await this.requestWakeLock();

    // stop() may have run while the wake lock request was awaited.
    if (!this.active || this.stopping || this.recorder !== recorder) return;

    recorder.start(TIMESLICE_MS);

    this.tickTimer = window.setInterval(() => {
      if (this.active && !this.stopping) {
        this.onEvent({ type: "tick", elapsedSec: this.elapsedNow() });
      }
    }, TICK_MS);

    this.watchdogTimer = window.setInterval(() => {
      if (this.active && !this.stopping && this.recorder && this.recorder.state !== "recording") {
        this.emitFailed("recorder-stopped");
      }
    }, WATCHDOG_MS);
  }

  stop(): void {
    if (!this.active || this.stopping) return;
    this.stopping = true;
    this.finalDurationSec = this.elapsedNow();
    this.clearTimers();
    document.removeEventListener("visibilitychange", this.onVisibility);
    this.releaseWakeLock();
    const rec = this.recorder;
    if (rec && rec.state !== "inactive") {
      try {
        rec.stop(); // onstop fires and finalize() assembles the blob
      } catch {
        this.finalize();
      }
    } else {
      // The recorder already died (watchdog case); salvage what we have.
      this.finalize();
    }
  }

  // ------------------------------------------------------------------
  // Internals
  // ------------------------------------------------------------------

  private elapsedNow(): number {
    return Math.max(0, Math.floor((Date.now() - this.startedAt) / 1000));
  }

  private emitFailed(reason: string): void {
    if (this.failedEmitted) return;
    this.failedEmitted = true;
    this.onEvent({ type: "failed", reason });
  }

  /** MediaRecorder onstop, or direct salvage when the recorder is dead. */
  private finalize(): void {
    if (!this.active) return;
    // A spontaneous stop (never requested via stop()) is a failure the UI
    // should surface, but the audio captured so far is still delivered.
    if (!this.stopping) this.emitFailed("recorder-stopped");

    const blob = new Blob(this.chunks, { type: this.mime });
    const mime = this.mime;
    const durationSec = this.stopping ? this.finalDurationSec : this.elapsedNow();
    const startedAt = this.startedAt;
    const sessionId = this.sessionId;

    this.teardown();
    this.onEvent({ type: "stopped", blob, mime, durationSec, startedAt });
    // Caller uploads from the blob; idb copy was only crash insurance.
    void this.clearPersisted(sessionId);
  }

  private teardown(): void {
    this.clearTimers();
    document.removeEventListener("visibilitychange", this.onVisibility);
    this.releaseWakeLock();
    if (this.stream) {
      for (const t of this.stream.getTracks()) {
        t.removeEventListener("ended", this.onTrackEnded);
        t.stop();
      }
    }
    this.stream = null;
    this.recorder = null;
    this.chunks = [];
    this.active = false;
    this.stopping = false;
    this.wasHidden = false;
  }

  private clearTimers(): void {
    if (this.tickTimer !== null) {
      window.clearInterval(this.tickTimer);
      this.tickTimer = null;
    }
    if (this.watchdogTimer !== null) {
      window.clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
  }

  private onTrackEnded = (): void => {
    if (this.active && !this.stopping) this.emitFailed("mic-ended");
  };

  private onVisibility = (): void => {
    if (!this.active) return;
    if (document.hidden) {
      this.wasHidden = true;
      return;
    }
    // Back to visible: the wake lock was auto-released while hidden.
    void this.requestWakeLock();
    if (!this.stopping && this.recorder && this.recorder.state !== "recording") {
      this.emitFailed("recorder-stopped");
    } else if (this.wasHidden && !this.stopping) {
      this.onEvent({ type: "tick", elapsedSec: this.elapsedNow() });
    }
    this.wasHidden = false;
  };

  // ---- wake lock ----

  private async requestWakeLock(): Promise<void> {
    try {
      const wl = (navigator as WakeLockNavigator).wakeLock;
      if (!wl) return;
      this.wakeLock = await wl.request("screen");
    } catch {
      // Wake lock denied or unsupported; recording continues without it.
    }
  }

  private releaseWakeLock(): void {
    const sentinel = this.wakeLock;
    this.wakeLock = null;
    if (sentinel) {
      sentinel.release().catch(() => {
        // already released by the browser
      });
    }
  }

  // ---- IndexedDB crash insurance (plain indexedDB API, no imports) ----

  private openDb(): Promise<IDBDatabase> {
    if (!this.dbPromise) {
      const p = new Promise<IDBDatabase>((resolve, reject) => {
        const req = indexedDB.open(REC_DB_NAME, 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(REC_STORE)) {
            db.createObjectStore(REC_STORE);
          }
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error ?? new Error("idb open failed"));
        req.onblocked = () => reject(new Error("idb open blocked"));
      });
      // Do not cache a rejection forever; allow a later retry.
      p.catch(() => {
        if (this.dbPromise === p) this.dbPromise = null;
      });
      this.dbPromise = p;
    }
    return this.dbPromise;
  }

  private async persistChunks(): Promise<void> {
    try {
      const db = await this.openDb();
      const record = {
        mime: this.mime,
        startedAt: this.startedAt,
        chunks: this.chunks.slice(),
      };
      const key = this.sessionId;
      await new Promise<void>((resolve, reject) => {
        const tx = db.transaction(REC_STORE, "readwrite");
        tx.objectStore(REC_STORE).put(record, key);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error ?? new Error("idb write failed"));
        tx.onabort = () => reject(tx.error ?? new Error("idb write aborted"));
      });
    } catch {
      // Best-effort only: the in-memory chunk list still has everything.
    }
  }

  private async clearPersisted(sessionId: string): Promise<void> {
    try {
      const db = await this.openDb();
      await new Promise<void>((resolve, reject) => {
        const tx = db.transaction(REC_STORE, "readwrite");
        tx.objectStore(REC_STORE).delete(sessionId);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error ?? new Error("idb delete failed"));
        tx.onabort = () => reject(tx.error ?? new Error("idb delete aborted"));
      });
      db.close();
      this.dbPromise = null;
    } catch {
      // Stale record will simply be overwritten or ignored next session.
    }
  }
}
