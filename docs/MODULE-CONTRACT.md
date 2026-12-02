# Module contract for parallel builders

Every module below is built by a different agent. Interfaces here are FROZEN -
import them exactly; do not rename or "improve" them. Shared types come from
`web/src/types.ts`; the REST surface from `docs/API-CONTRACT.md`.

## web/src/ink/engine.ts (pure TS, no React)

```ts
export interface InkEngineOptions {
  canvas: HTMLCanvasElement;          // overlay canvas, page coordinate space
  pageW: number; pageH: number;       // PDF points
  getTool(): { tool: "pen" | "highlighter" | "eraser"; color: string; size: number };
  getRecElapsed(): number | null;     // seconds into active recording, or null
  onStrokeCommit(s: Stroke): void;    // called when a stroke finishes
  onStrokesErased(ids: string[]): void;
}
export class InkEngine {
  constructor(opts: InkEngineOptions);
  setStrokes(strokes: Stroke[]): void; // full redraw from model
  resize(cssW: number, cssH: number, dpr: number): void;
  undo(): Stroke | null;               // returns the stroke removed (engine-local stack)
  destroy(): void;
}
```
Behavior: pointerdown with `pointerType === "pen"` (or "mouse" for desktop)
starts a stroke; touch is IGNORED (pan/zoom handled by the view via touch).
`touch-action` is set by the view, not the engine. Uses perfect-freehand's
`getStroke` for outlines; highlighter = 40% alpha, wider. Eraser tool =
stroke-level hit test (see eraser.ts). Canvas context created with
`{ desynchronized: true }`. Live stroke drawn incrementally; committed strokes
re-rendered from the model on `setStrokes`.

## web/src/ink/eraser.ts

```ts
export function hitStrokes(strokes: Stroke[], x: number, y: number, radius: number): string[];
```

## web/src/pdf/pdfDoc.ts (pure TS wrapper over pdfjs-dist)

```ts
export interface PdfPageInfo { w: number; h: number }  // PDF points
export class PdfDoc {
  static async open(data: ArrayBuffer): Promise<PdfDoc>;
  readonly numPages: number;
  pageInfo(page: number): PdfPageInfo;                  // 1-based
  renderTo(canvas: HTMLCanvasElement, page: number, scale: number): Promise<void>;
  destroy(): void;
}
```
Worker: `pdfjs-dist` legacy build; `GlobalWorkerOptions.workerSrc` set to the
bundled worker via Vite `?url` import. Render scale capped by caller.

## web/src/audio/recorder.ts (pure TS, no React)

```ts
export type RecorderEvent =
  | { type: "tick"; elapsedSec: number }
  | { type: "failed"; reason: string }    // watchdog fired - UI shows red banner + beep
  | { type: "stopped"; blob: Blob; mime: string; durationSec: number; startedAt: number };
export class LectureRecorder {
  constructor(onEvent: (e: RecorderEvent) => void);
  async start(): Promise<void>;   // getUserMedia + MediaRecorder timeslice 30_000
  stop(): void;
  get elapsedSec(): number | null; // null when not recording
}
```
Behavior: chunks appended to an IndexedDB record (store "recchunks") as they
arrive so a crash loses <=30s. Wake lock requested on start, re-requested on
visibilitychange. Watchdog: every 5s assert `state === "recording"` and page
visible; else emit `failed`. On stop, assemble chunks into one Blob.

## web/src/store/db.ts (idb wrapper)

```ts
export const db: Promise<IDBPDatabase>;  // name "notedawg", version 1
// object stores: classes (key id), notes (key id), pages (key id),
// docs (key id: DocMeta), docblobs (key docId: ArrayBuffer),
// recchunks (key recId: Blob[] meta), mutationQueue (key qid autoIncrement)
```

## web/src/store/sync.ts

```ts
export function apiFetch(path: string, init?: RequestInit): Promise<Response>; // adds bearer token from localStorage "nd_token", base from location.origin
export async function enqueue(m: Omit<QueuedMutation, "qid" | "queuedAt">): Promise<void>;
export function startSyncLoop(onState: (s: { queued: number; online: boolean }) => void): void;
// flush triggers: window "online", document visibilitychange, 15s interval
export async function pullClass(classId: string): Promise<void>; // prefetch notes+pages+docs+blobs into idb
```

## web/src/state/appState.ts (zustand)

```ts
interface AppState {
  classes: ClassInfo[]; currentClassId: string | null;
  currentNote: Note | null; pages: Record<string, Page>;
  tool: "pen" | "highlighter" | "eraser" | "text" | "pan";
  penColor: string; penSize: number;
  recElapsed: number | null;
  syncState: { queued: number; online: boolean };
  // actions: loadClasses, openClass, openNote, updatePage(local+enqueue),
  // addPage(afterIndex, background?), setTool, setRec, applyServer(page)
}
export const useApp: UseBoundStore<StoreApi<AppState>>;
```

## Views (React) - web/src/views + components

- `Library.tsx`: class cards grid (color accent, name) -> notes list for the
  selected class (title + updatedAt), "New note" button, settings gear ->
  `SettingsModal` (token entry, per-class recording toggles - toggle hidden
  entirely when `lockedOff`).
- `NoteEditor.tsx`: vertical page stack (virtualized: render current page +/-1,
  placeholders elsewhere), per-page: background canvas (pdf render or blank
  style) + ink overlay canvas + absolutely-positioned TextBlocks. Toolbar
  (pen/highlighter/eraser/text/pan, color, size, undo, add-page,
  import-deck -> DocPicker, record button -> RecordBar). Two-finger touch pans
  the scroll container; pen inks. Pinch zoom = CSS transform scale on the page
  wrapper (0.5-3x), re-render pdf at snapped scale on gesture end.
- `DocPicker.tsx`: lists class docs (GET /api/classes/<id>/docs, cached in
  idb), tap -> POST /api/notes/<id>/import with pageSizes extracted client-side
  via PdfDoc, then reload note.
- `RecordBar.tsx`: elapsed timer, stop button, red failure banner + beep on
  recorder "failed" event; on "stopped" uploads blob (enqueue-style with
  direct fetch + retry; keeps chunks in idb until 2xx).
- Upload rule: recording button only visible when class.recordingAllowed and
  not lockedOff; server 403 is surfaced as a toast, never silently dropped.

## Styling

Plain CSS in `web/src/app.css`. Dark-friendly neutral palette; NO light-gray-
on-white text (contrast rule: secondary text on light backgrounds >= 7:1,
use #4a5560 or darker). No CSS framework. Touch targets >= 44px.
