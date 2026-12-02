// NoteDawg shared data model. This file is the contract between the PWA,
// the mini server, and the laptop worker. Servers store these shapes as
// plain JSON files; do not add fields the server would have to interpret.

export interface ClassInfo {
  id: string;            // short slug, e.g. "ds210"
  name: string;          // display name, e.g. "DS 210 - Data Systems"
  vaultFolder: string;   // course folder name under the vault term folder
  recordingAllowed: boolean;
  lockedOff: boolean;    // true = recording can never be enabled
  color: string;         // hex accent for the library card
  order: number;
  canvasCourseId?: number;  // Canvas course ID (v1.1)
  meeting?: {
    days: number[];      // ISO weekdays, 1=Mon..5=Fri
    start: string;       // "HH:MM" local America/New_York
    end: string;         // "HH:MM"
    room: string;
  } | null;
}

export interface Note {
  id: string;
  classId: string;
  title: string;
  pageIds: string[];     // ordered; page insertion splices this array
  createdAt: number;     // ms epoch
  updatedAt: number;
}

// A single ink stroke. pts are [x, y, pressure] triples in page coordinates
// (PDF points; blank pages are 612x792). tRec is seconds since the active
// recording started, or null when nothing was recording.
export interface Stroke {
  id: string;
  tool: "pen" | "highlighter";
  color: string;
  size: number;
  pts: [number, number, number][];
  t0: number;            // ms epoch when the stroke started
  tRec: number | null;
}

export interface TextBlockData {
  id: string;
  x: number;
  y: number;
  w: number;
  size: number;          // font size in page points
  text: string;
  tRec: number | null;
}

export type PageBackground =
  | { type: "pdf"; docId: string; page: number }   // 1-based PDF page
  | { type: "blank"; style: "plain" | "lined" | "grid" };

export interface Page {
  id: string;
  noteId: string;
  w: number;             // page width in PDF points
  h: number;
  background: PageBackground;
  strokes: Stroke[];
  texts: TextBlockData[];
  rev: number;           // server-owned; client sends what it last saw
  updatedAt: number;
}

export interface DocMeta {
  id: string;
  classId: string;
  name: string;          // original filename, e.g. "Lecture 5 - OS Hardening.pdf"
  pages: number;
  bytes: number;
  uploadedAt: number;
}

export type RecordingStatus = "uploaded" | "transcribed" | "noted" | "failed";

export interface RecordingMeta {
  id: string;
  noteId: string;
  classId: string;
  startedAt: number;     // ms epoch
  durationSec: number;
  mime: string;          // e.g. "audio/mp4"
  source: "ipad" | "laptop";
  status: RecordingStatus;
  transcriptFile: string | null;
  styleNoteVaultPath: string | null;
}

// ---- v1.1: schedule + agenda (docs/API-CONTRACT.md "v1.1 additions") ----

export type AgendaKind = "assignment" | "quiz" | "exam" | "event" | "lecture-action";

export interface AgendaItem {
  id: string;             // "canvas-a<assignmentId>" | "lect-<recId8>-<n>"
  date: string;           // "YYYY-MM-DD" local America/New_York
  time: string | null;    // "HH:MM" or null (all-day / no due time)
  classId: string | null;
  title: string;
  kind: AgendaKind;
  points: number | null;
  url: string | null;     // Canvas html_url; null for lecture items
  source: "canvas" | "lecture";
  done: boolean;
  updatedAt: number;      // ms epoch, server-stamped
}

// GET /api/schedule/now. classId is set while now falls in [start-20min, end]
// of a meeting block; otherwise null, with the next block within 12h (if any).
export interface ScheduleNow {
  classId: string | null;
  className?: string;
  room?: string;
  until?: string;          // "HH:MM" end of the live block
  suggestedTitle?: string; // e.g. "DS 210 lecture 2026-01-12"
  next?: {
    classId: string;
    className: string;
    room: string;
    startsAt: string;
  } | null;
}

// ---- v1.4: live lecture notes (docs/API-CONTRACT.md "v1.4 additions") ----

export type LiveNoteKind =
  | "topic"
  | "definition"
  | "keyword"
  | "deadline"
  | "date"
  | "event"
  | "note";

// One fast-path note extracted from the live transcript.
export interface LiveNote {
  t: string;              // "MM:SS" offset into the live session
  kind: LiveNoteKind;
  text: string;
}

// live/<liveId>/meta.json; also the row shape of GET /api/live/active.
export interface LiveSessionMeta {
  liveId: string;
  noteId: string;
  classId: string;
  startedAt: number;      // ms epoch
  status: "live" | "stopped";
  lastSeq: number;
  consumedSeq: number;
}

// GET /api/live/<liveId>/state - polled ~8s by the Live view.
export interface LiveState {
  status: "live" | "stopped";
  lastSeq: number;
  consumedSeq: number;
  notes: LiveNote[];
  transcriptTail: string[]; // last ~12 raw transcript lines
}

// ---- v1.5: new-note title suggestions (docs/API-CONTRACT.md "v1.5 additions") ----

// One ranked chip from GET /api/suggest/titles. source: "schedule" = a class
// meeting block, "gcal" = a personal calendar event, "agenda" = a due item.
export interface TitleSuggestion {
  title: string;
  source: "schedule" | "gcal" | "agenda";
  classId: string | null;
  reason: string;         // short human string, e.g. "in class now", "due Wed"
}

// ---- v1.6: class files + desktop editing ----

export type FileEditStatus =
  | "idle"
  | "requested"
  | "opened"
  | "saved"
  | "failed";

// files/<fileId>.json on the mini. Versions are kept forever: a bad save must
// never destroy a document.
export interface FileMeta {
  id: string;
  classId: string;
  name: string;
  ext: string;
  version: number;
  size: number;
  createdAt: number;
  updatedAt: number;
  hasPreview: boolean;
  edit: {
    status: FileEditStatus;
    requestedAt: number | null;
    message: string | null;
  };
}

// Mutation queue entry persisted in IndexedDB until the server confirms it.
export interface QueuedMutation {
  qid: number;           // auto-increment key
  method: "PUT" | "POST";
  path: string;          // e.g. "/api/pages/<id>"
  body: unknown;
  queuedAt: number;
}

// ---- v1.8: sharing + coauthoring ----

export type ShareMode = "view" | "edit";
export type ShareState = "active" | "revoked" | "expired";

// A share link. shareId IS the credential, so it is long, expiring and
// revocable; state is computed server-side and never trusted from the client.
export interface Share {
  shareId: string;
  fileId: string;
  classId: string | null;
  mode: ShareMode;
  label: string | null;
  createdAt: number;
  expiresAt: number;
  revokedAt: number | null;
  lastUsedAt: number | null;
  uses: number;
  state: ShareState;
}

/* ---- v1.10: scratchpads + drill-down materials ---- */

/** A scratchpad is an ordinary FileMeta carrying these two extra fields. */
export type ScratchpadKind = "mine" | "shared";

export interface MaterialItem {
  id: string;
  name: string | null;
  kind: "deck" | "file" | "canvas" | "note";
  ext?: string | null;
  url?: string | null;
  date?: string | null;
  done?: boolean;
  uploadedAt?: number;
  updatedAt?: number;
}

export interface MaterialGroup {
  key: string;
  label: string;
  items: MaterialItem[];
}

export interface MaterialsResponse {
  noteId: string;
  classId: string;
  groups: MaterialGroup[];
}

/* ---- v1.12: PUP ---- */

export type PupKind =
  | "definition"
  | "answer"
  | "connection"
  | "deadline"
  | "correction";

export interface PupProposal {
  id: string;
  noteId: string;
  classId: string;
  at: number;
  kind: PupKind | string;
  text: string;
  /** The lecture phrase that prompted this, so it can be checked not trusted. */
  basis: string | null;
  t: string | null;
  confidence: "high" | "medium" | "low";
  status: "new" | "kept" | "dismissed";
}

export interface PupState {
  classId: string;
  allowed: boolean;
  lockedOff: boolean;
  reason: string | null;
  aiUseLog: string | null;
}
