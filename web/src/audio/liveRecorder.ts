// NoteDawg live lecture recorder (v1.4, docs/API-CONTRACT.md "live lecture
// notes"). Pure TypeScript, no React. Standalone sibling of recorder.ts
// (which stays untouched); RecordBar picks this class only after
// POST /api/live/start succeeded.
//
// Dual-recorder design (the whole point of this module): start() calls
// getUserMedia ONCE and feeds the single stream to TWO MediaRecorders at the
// same time (multiple recorders on one MediaStream is supported; each gets
// its own copy of the track data).
//
//   1. The FULL recorder runs for the entire session with the same 30s
//      timeslice + IndexedDB crash insurance recorder.ts uses, and produces
//      the one continuous blob the normal upload pipeline expects at stop.
//      The contract's full-recording path is therefore UNCHANGED: chunks cut
//      by timeslice from a single MediaRecorder are one unbroken encoder
//      stream, so concatenating them is valid (exactly what recorder.ts
//      ships today), and a crash still loses at most 30 seconds.
//
//   2. The CYCLE recorder is stopped and re-created every ~45s. Every cycle
//      gets a fresh encoder and fresh container headers, so each segment is
//      a COMPLETE standalone audio file - which is what the live
//      transcription worker needs. Timeslice chunks would NOT decode on
//      their own, and concatenating separate complete files is not valid
//      audio either; cycling is the only shape that satisfies both sides.
//      The next cycle starts before the old one is stopped, so segment
//      boundaries overlap by a few ms instead of leaving a gap.
//
// Segment uploads ride an ordered queue (seq 1, 2, 3...): each segment gets
// up to 3 attempts with backoff; on persistent failure the recorder emits a
// "degraded" event, KEEPS RECORDING and KEEPS QUEUEING - a lecture recording
// must never die because an upload failed. The queue re-drains when the next
// segment lands, when the browser comes back online, and on a slow timer. A
// 4xx (other than 408/429) means the server will never accept this session's
// chunks, so uploading stops for good while recording continues. Every
// segment is also persisted to its own IndexedDB ("notedawg-live") the
// moment it is cut; RecordBar calls clearLivePersisted() once the final
// full-recording upload succeeds, mirroring its recchunks cleanup.
//
// Events mirror the RecorderEvent contract (tick / failed / stopped), plus
// the live-only "degraded" flag, so RecordBar treats both recorders alike.

import type { RecorderEvent } from "./recorder";

export type LiveRecorderEvent =
  | RecorderEvent
  | { type: "degraded"; degraded: boolean };

export interface LiveRecorderOptions {
  onEvent: (e: LiveRecorderEvent) => void;
  /* POST /api/live/<id>/chunk, injected so this module stays transport-free
     like recorder.ts. Resolves to the raw Response (the retry policy lives
     here, not in the client) and may reject on network failure. */
  uploadChunk: (seq: number, blob: Blob, mime: string) => Promise<Response>;
}

const MIME_PREFERENCE = ["audio/mp4", "audio/webm;codecs=opus", "audio/webm", ""];
const SEGMENT_MS = 45_000;
const FULL_TIMESLICE_MS = 30_000;
const TICK_MS = 1_000;
const WATCHDOG_MS = 5_000;
const REDRAIN_MS = 20_000;
const CHUNK_ATTEMPTS = 3; /* 1 try + 2 retries per drain pass */
const CHUNK_BACKOFF_MS = [2_000, 5_000];
const MAX_CYCLE_RESTARTS = 5;

/* Own tiny database (recorder.ts owns "notedawg-rec"); keys are
   "<sessionId>:full" for the continuous chunk list and
   "<sessionId>:seg:<seq>" for each complete segment. */
const LIVE_DB_NAME = "notedawg-live";
const LIVE_STORE = "segments";

interface QueuedSegment {
  seq: number;
  blob: Blob;
  mime: string;
}

/* Minimal local wake lock typings, same rationale as recorder.ts. */
interface WakeLockSentinelLike {
  release(): Promise<void>;
}
type WakeLockNavigator = Navigator & {
  wakeLock?: { request(type: "screen"): Promise<WakeLockSentinelLike> };
};

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export class LiveLectureRecorder {
  private readonly onEvent: (e: LiveRecorderEvent) => void;
  private readonly uploadChunk: LiveRecorderOptions["uploadChunk"];

  private stream: MediaStream | null = null;
  private fullRec: MediaRecorder | null = null;
  private fullChunks: Blob[] = [];
  private cycleRec: MediaRecorder | null = null;
  private cycleGen = 0;
  private cycleRestarts = 0;
  private cycleDead = false;

  private preferredMime = "";
  private mime = "";
  private sessionId = "";
  private startedAtMsInternal = 0;
  private finalDurationSec = 0;

  private active = false;
  private stopping = false;
  private failedEmitted = false;
  private wasHidden = false;

  private tickTimer: number | null = null;
  private watchdogTimer: number | null = null;
  private cycleTimer: number | null = null;
  private drainTimer: number | null = null;
  private wakeLock: WakeLockSentinelLike | null = null;
  private dbPromise: Promise<IDBDatabase> | null = null;

  private seq = 0;
  private queue: QueuedSegment[] = [];
  private draining = false;
  private degraded = false;
  private uploadsDead = false;

  constructor(opts: LiveRecorderOptions) {
    this.onEvent = opts.onEvent;
    this.uploadChunk = opts.uploadChunk;
  }

  get elapsedSec(): number | null {
    if (!this.active) return null;
    return this.elapsedNow();
  }

  /** ms epoch of the session start, or null before start()/after failure. */
  get startedAtMs(): number | null {
    return this.active ? this.startedAtMsInternal : null;
  }

  get isDegraded(): boolean {
    return this.degraded;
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

    this.preferredMime =
      MIME_PREFERENCE.find((t) => t === "" || MediaRecorder.isTypeSupported(t)) ?? "";

    let fullRec: MediaRecorder;
    try {
      fullRec = this.preferredMime
        ? new MediaRecorder(stream, { mimeType: this.preferredMime })
        : new MediaRecorder(stream);
    } catch {
      stream.getTracks().forEach((t) => t.stop());
      this.emitFailed("recorder-unsupported");
      return;
    }

    this.stream = stream;
    this.fullRec = fullRec;
    this.fullChunks = [];
    this.sessionId = `live-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    this.mime = fullRec.mimeType || this.preferredMime || "audio/webm";
    this.startedAtMsInternal = Date.now();
    this.finalDurationSec = 0;
    this.active = true;
    this.stopping = false;
    this.wasHidden = false;
    this.cycleGen = 0;
    this.cycleRestarts = 0;
    this.cycleDead = false;
    this.seq = 0;
    this.queue = [];
    this.degraded = false;
    this.uploadsDead = false;

    fullRec.ondataavailable = (e: BlobEvent) => {
      if (e.data && e.data.size > 0) {
        this.fullChunks.push(e.data);
        void this.persistFull();
      }
    };
    fullRec.onerror = () => this.emitFailed("recorder-error");
    fullRec.onstop = () => this.finalize();

    const track = stream.getAudioTracks()[0];
    if (track) track.addEventListener("ended", this.onTrackEnded);

    document.addEventListener("visibilitychange", this.onVisibility);
    window.addEventListener("online", this.onOnline);
    await this.requestWakeLock();

    // stop() may have run while the wake lock request was awaited.
    if (!this.active || this.stopping || this.fullRec !== fullRec) return;

    fullRec.start(FULL_TIMESLICE_MS);
    this.startCycle();

    this.tickTimer = window.setInterval(() => {
      if (this.active && !this.stopping) {
        this.onEvent({ type: "tick", elapsedSec: this.elapsedNow() });
      }
    }, TICK_MS);

    /* The watchdog guards the FULL recorder only: it carries the audio that
       matters. A dead cycle recorder just degrades live notes. */
    this.watchdogTimer = window.setInterval(() => {
      if (this.active && !this.stopping && this.fullRec && this.fullRec.state !== "recording") {
        this.emitFailed("recorder-stopped");
      }
    }, WATCHDOG_MS);

    /* Slow re-drain so a recovered network clears the backlog even when no
       new segment arrives for a while. */
    this.drainTimer = window.setInterval(() => {
      if (this.queue.length > 0) void this.drain();
    }, REDRAIN_MS);
  }

  stop(): void {
    if (!this.active || this.stopping) return;
    this.stopping = true;
    this.finalDurationSec = this.elapsedNow();
    this.clearTimers();
    document.removeEventListener("visibilitychange", this.onVisibility);
    this.releaseWakeLock();

    /* Cut the final (partial) segment; its onstop enqueues one last upload. */
    const cyc = this.cycleRec;
    this.cycleRec = null;
    this.cycleGen++;
    if (cyc && cyc.state !== "inactive") {
      try {
        cyc.stop();
      } catch {
        /* the final live segment is lost; the full blob still has the audio */
      }
    }

    const rec = this.fullRec;
    if (rec && rec.state !== "inactive") {
      try {
        rec.stop(); // onstop fires and finalize() assembles the blob
      } catch {
        this.finalize();
      }
    } else {
      // The full recorder already died (watchdog case); salvage what we have.
      this.finalize();
    }
  }

  // ------------------------------------------------------------------
  // Cycling: one complete standalone file every ~45s
  // ------------------------------------------------------------------

  private startCycle(): void {
    if (!this.stream || !this.active || this.stopping || this.cycleDead) return;
    const gen = ++this.cycleGen;

    let rec: MediaRecorder;
    try {
      rec = this.preferredMime
        ? new MediaRecorder(this.stream, { mimeType: this.preferredMime })
        : new MediaRecorder(this.stream);
    } catch {
      this.markCycleDead("cycle-create");
      return;
    }

    const chunks: Blob[] = [];
    rec.ondataavailable = (e: BlobEvent) => {
      if (e.data && e.data.size > 0) chunks.push(e.data);
    };
    rec.onstop = () => {
      /* Always deliver the audio this cycle captured... */
      this.emitSegment(chunks);
      /* ...but only the current generation manages the cycle slot. */
      if (gen !== this.cycleGen) return;
      this.cycleRec = null;
      if (this.active && !this.stopping) {
        /* Spontaneous stop (not a rotation, not shutdown): try to keep
           cycling; a flapping recorder gets retired instead of looping. */
        this.cycleRestarts += 1;
        if (this.cycleRestarts > MAX_CYCLE_RESTARTS) this.markCycleDead("cycle-flapping");
        else this.startCycle();
      }
    };
    rec.onerror = () => {
      /* onstop follows and handles restart/retirement; just log here. */
      console.error("[live] cycle recorder error");
    };

    try {
      rec.start(); // no timeslice: all data arrives when the cycle stops
    } catch {
      this.markCycleDead("cycle-start");
      return;
    }
    this.cycleRec = rec;
    this.cycleTimer = window.setTimeout(() => this.rotateCycle(), SEGMENT_MS);
  }

  private rotateCycle(): void {
    this.cycleTimer = null;
    if (!this.active || this.stopping) return;
    const old = this.cycleRec;
    this.cycleRec = null;
    /* Start the successor first so the mic never has a coverage gap; the
       few ms of overlap at the boundary are harmless for transcription. */
    this.startCycle();
    if (old && old.state !== "inactive") {
      try {
        old.stop(); // its onstop assembles + enqueues the finished segment
      } catch {
        /* this segment is lost; the full recorder still has the audio */
      }
    }
  }

  private markCycleDead(reason: string): void {
    if (this.cycleDead) return;
    this.cycleDead = true;
    console.error(`[live] cycling stopped permanently (${reason}); recording continues`);
    if (this.cycleTimer !== null) {
      window.clearTimeout(this.cycleTimer);
      this.cycleTimer = null;
    }
    /* Live notes stall from here on, but the recording itself is fine. */
    this.setDegraded(true);
  }

  private emitSegment(chunks: Blob[]): void {
    const blob = new Blob(chunks, { type: this.mime });
    if (blob.size === 0) return;
    const seq = ++this.seq;
    void this.persistSegment(seq, blob);
    this.queue.push({ seq, blob, mime: this.mime });
    void this.drain();
  }

  // ------------------------------------------------------------------
  // Upload queue: ordered, retried, never fatal for the recording
  // ------------------------------------------------------------------

  private async drain(): Promise<void> {
    if (this.draining || this.uploadsDead) return;
    this.draining = true;
    try {
      while (this.queue.length > 0) {
        const item = this.queue[0];
        const outcome = await this.uploadSegment(item);
        if (outcome === "ok") {
          this.queue.shift();
          continue;
        }
        if (outcome === "fatal") {
          /* The server refused outright (session gone, gate flipped):
             retrying is pointless. Segments stay in IndexedDB and the full
             recording still uploads normally at stop. */
          this.uploadsDead = true;
          this.setDegraded(true);
          return;
        }
        /* Transient failure: leave the queue intact; the next segment, an
           "online" event, or the re-drain timer kicks another pass. */
        this.setDegraded(true);
        return;
      }
      this.setDegraded(false);
    } finally {
      this.draining = false;
    }
  }

  private async uploadSegment(item: QueuedSegment): Promise<"ok" | "fatal" | "failed"> {
    for (let attempt = 0; attempt < CHUNK_ATTEMPTS; attempt++) {
      try {
        const res = await this.uploadChunk(item.seq, item.blob, item.mime);
        if (res.ok) return "ok";
        if (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429) {
          console.error(`[live] chunk ${item.seq} refused (HTTP ${res.status})`);
          return "fatal";
        }
        console.error(`[live] chunk ${item.seq} got HTTP ${res.status}`);
      } catch (err) {
        console.error(`[live] chunk ${item.seq} network failure`, err);
      }
      if (attempt < CHUNK_ATTEMPTS - 1) await sleep(CHUNK_BACKOFF_MS[attempt]);
    }
    return "failed";
  }

  private setDegraded(degraded: boolean): void {
    if (this.degraded === degraded) return;
    this.degraded = degraded;
    this.onEvent({ type: "degraded", degraded });
  }

  private onOnline = (): void => {
    if (this.queue.length > 0) void this.drain();
  };

  // ------------------------------------------------------------------
  // Internals (mirroring recorder.ts)
  // ------------------------------------------------------------------

  private elapsedNow(): number {
    return Math.max(0, Math.floor((Date.now() - this.startedAtMsInternal) / 1000));
  }

  private emitFailed(reason: string): void {
    if (this.failedEmitted) return;
    this.failedEmitted = true;
    this.onEvent({ type: "failed", reason });
  }

  /** Full recorder onstop, or direct salvage when it is dead. */
  private finalize(): void {
    if (!this.active) return;
    if (!this.stopping) this.emitFailed("recorder-stopped");

    const blob = new Blob(this.fullChunks, { type: this.mime });
    const mime = this.mime;
    const durationSec = this.stopping ? this.finalDurationSec : this.elapsedNow();
    const startedAt = this.startedAtMsInternal;

    this.teardown();
    this.onEvent({ type: "stopped", blob, mime, durationSec, startedAt });
    /* Unlike recorder.ts, the IndexedDB copies are NOT cleared here: the
       contract keeps every segment until the final full-recording upload
       succeeds. RecordBar calls clearLivePersisted() at that point. The
       in-flight segment queue keeps draining best-effort after stopped. */
  }

  private teardown(): void {
    this.clearTimers();
    document.removeEventListener("visibilitychange", this.onVisibility);
    window.removeEventListener("online", this.onOnline);
    this.releaseWakeLock();
    if (this.stream) {
      for (const t of this.stream.getTracks()) {
        t.removeEventListener("ended", this.onTrackEnded);
        t.stop();
      }
    }
    this.stream = null;
    this.fullRec = null;
    this.cycleRec = null;
    this.fullChunks = [];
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
    if (this.cycleTimer !== null) {
      window.clearTimeout(this.cycleTimer);
      this.cycleTimer = null;
    }
    if (this.drainTimer !== null) {
      window.clearInterval(this.drainTimer);
      this.drainTimer = null;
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
    if (!this.stopping && this.fullRec && this.fullRec.state !== "recording") {
      this.emitFailed("recorder-stopped");
      return;
    }
    if (this.wasHidden && !this.stopping) {
      this.onEvent({ type: "tick", elapsedSec: this.elapsedNow() });
      /* Background timer throttling can leave a cycle overdue (a too-long
         segment) or the cycle slot empty; rotate to a fresh one now. */
      if (!this.cycleDead && (this.cycleRec === null || this.cycleRec.state !== "recording")) {
        if (this.cycleTimer !== null) {
          window.clearTimeout(this.cycleTimer);
          this.cycleTimer = null;
        }
        this.rotateCycle();
      }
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
      const p = openLiveDb();
      // Do not cache a rejection forever; allow a later retry.
      p.catch(() => {
        if (this.dbPromise === p) this.dbPromise = null;
      });
      this.dbPromise = p;
    }
    return this.dbPromise;
  }

  /* Continuous chunk list, same record shape recorder.ts persists. */
  private async persistFull(): Promise<void> {
    try {
      const db = await this.openDb();
      const record = {
        mime: this.mime,
        startedAt: this.startedAtMsInternal,
        chunks: this.fullChunks.slice(),
      };
      await idbPut(db, `${this.sessionId}:full`, record);
    } catch {
      // Best-effort only: the in-memory chunk list still has everything.
    }
  }

  private async persistSegment(seq: number, blob: Blob): Promise<void> {
    try {
      const db = await this.openDb();
      const record = { seq, mime: this.mime, savedAt: Date.now(), blob };
      await idbPut(db, `${this.sessionId}:seg:${seq}`, record);
    } catch {
      // Best-effort only: the segment is still queued in memory.
    }
  }
}

// ------------------------------------------------------------------
// Module-level idb helpers
// ------------------------------------------------------------------

function openLiveDb(): Promise<IDBDatabase> {
  return new Promise<IDBDatabase>((resolve, reject) => {
    const req = indexedDB.open(LIVE_DB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(LIVE_STORE)) {
        db.createObjectStore(LIVE_STORE);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error ?? new Error("idb open failed"));
    req.onblocked = () => reject(new Error("idb open blocked"));
  });
}

function idbPut(db: IDBDatabase, key: string, value: unknown): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    const tx = db.transaction(LIVE_STORE, "readwrite");
    tx.objectStore(LIVE_STORE).put(value, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error("idb write failed"));
    tx.onabort = () => reject(tx.error ?? new Error("idb write aborted"));
  });
}

/* Drops every persisted live record (full chunk list + segments). Only one
   live recording runs at a time, so RecordBar clears the whole store once
   the final full-recording upload lands - the same reasoning as its
   recchunks cleanup. */
export async function clearLivePersisted(): Promise<void> {
  try {
    const db = await openLiveDb();
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(LIVE_STORE, "readwrite");
      tx.objectStore(LIVE_STORE).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error ?? new Error("idb clear failed"));
      tx.onabort = () => reject(tx.error ?? new Error("idb clear aborted"));
    });
    db.close();
  } catch {
    // Stale records are harmless; they get cleared after the next session.
  }
}
