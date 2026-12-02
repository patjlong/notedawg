/*
 * NoteEditor: vertical, virtualized page stack.
 * - Only the current page +/-1 get real canvases; others are sized placeholders.
 * - Each rendered page: background canvas (PdfDoc.renderTo at
 *   min(devicePixelRatio, 2) * zoom, or a procedurally drawn blank style),
 *   an InkEngine overlay, and absolutely positioned TextBlocks.
 * - Zoom buttons (fit / 150% / 200%) scale the page's CSS box and re-render
 *   canvases at the matching backing scale, clamped 0.5-3x.
 * - The scroll container gets touch-action: pan-y; the ink overlay gets
 *   touch-action: none (the engine ignores touch pointers), so a light manual
 *   touch-pan handler keeps finger scrolling working over the overlay.
 * - Autosave: stroke commits / erases / text edits flow through
 *   appState.updatePage (store + idb now, PUT enqueued debounced 800ms).
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  CSSProperties,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
} from "react";
import { InkEngine } from "../ink/engine";
import { hitStrokes } from "../ink/eraser";
import { useApp } from "../state/appState";
import { api, revokeRecordingUrls } from "../api/client";
import { getPdf } from "../lib/pdfCache";
import { Toolbar } from "../components/Toolbar";
import { RecordBar } from "../components/RecordBar";
import { ReplayBar } from "../components/ReplayBar";
import type { ReplayControl } from "../components/ReplayBar";
import { TextBlock } from "../components/TextBlock";
import { DocPicker } from "./DocPicker";
import { ScratchpadPane } from "../components/ScratchpadPane";
import { MaterialsDrawer } from "../components/MaterialsDrawer";
import { PupPanel } from "../components/PupPanel";
import { FeedbackButton } from "../components/FeedbackButton";
import type { Page, RecordingMeta, TextBlockData } from "../types";

const PAGE_GAP = 16;
const H_PAD = 16;
const MAX_PAGE_CSS_W = 900; /* "fit" width cap on very wide screens */
const ZOOMS = [
  { label: "Fit", z: 1 },
  { label: "150%", z: 1.5 },
  { label: "200%", z: 2 },
];

/* Tap-to-replay: rewind this many seconds before the tapped ink's tRec so the
   sentence that produced the ink is heard from its start. */
const REPLAY_LEAD_SEC = 3;
/* Generous finger-sized hit radius for replay taps, in CSS pixels; converted
   to page points at the page's current on-screen scale. */
const REPLAY_TAP_RADIUS_CSS = 18;
const TAP_PULSE_MS = 600;
/* TextBlock renders at line-height 1.3 (app.css); used to estimate a block's
   bounding-box height for replay hit testing. */
const TEXT_LINE_HEIGHT = 1.3;

function clampZoom(z: number): number {
  return Math.min(3, Math.max(0.5, z));
}

function backingDpr(): number {
  return Math.min(window.devicePixelRatio || 1, 2);
}

/* ---------- blank page backgrounds (plain / lined / grid) ---------- */

function drawBlankBackground(
  canvas: HTMLCanvasElement,
  page: Page,
  style: "plain" | "lined" | "grid",
  scale: number
): void {
  canvas.width = Math.max(1, Math.round(page.w * scale));
  canvas.height = Math.max(1, Math.round(page.h * scale));
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(scale, 0, 0, scale, 0, 0);
  ctx.fillStyle = "#fbfbf8";
  ctx.fillRect(0, 0, page.w, page.h);
  ctx.lineWidth = 0.75;
  if (style === "lined") {
    ctx.strokeStyle = "#b9c6d8";
    for (let y = 72; y < page.h - 24; y += 24) {
      ctx.beginPath();
      ctx.moveTo(36, y);
      ctx.lineTo(page.w - 36, y);
      ctx.stroke();
    }
  } else if (style === "grid") {
    ctx.strokeStyle = "#d3dae3";
    for (let x = 18; x < page.w; x += 18) {
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, page.h);
      ctx.stroke();
    }
    for (let y = 18; y < page.h; y += 18) {
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(page.w, y);
      ctx.stroke();
    }
  }
}

/* ---------- a single rendered page ---------- */

interface PageViewProps {
  page: Page;
  cssW: number;
  zoom: number;
  replayTap: boolean;
  onReplayTap(tRec: number): void;
  registerEngine(id: string, engine: InkEngine | null): void;
}

function PageView({ page, cssW, zoom, replayTap, onReplayTap, registerEngine }: PageViewProps) {
  const tool = useApp((s) => s.tool);
  const cssH = cssW * (page.h / page.w);
  const scale = cssW / page.w; /* css px per page point */
  const bgRef = useRef<HTMLCanvasElement>(null);
  const inkRef = useRef<HTMLCanvasElement>(null);
  const textRef = useRef<HTMLDivElement>(null);
  const engineRef = useRef<InkEngine | null>(null);
  const [editingText, setEditingText] = useState<string | null>(null);
  /* gold tap pulse, positioned in page coordinates so zoom keeps it in place */
  const [pulse, setPulse] = useState<{ x: number; y: number; key: number } | null>(null);
  const pulseTimer = useRef<number | null>(null);
  useEffect(() => {
    return () => {
      if (pulseTimer.current !== null) window.clearTimeout(pulseTimer.current);
    };
  }, []);

  /* latest layout/strokes for the creation effect without re-creating */
  const dimsRef = useRef({ cssW, cssH });
  dimsRef.current = { cssW, cssH };
  const strokesRef = useRef(page.strokes);
  strokesRef.current = page.strokes;

  /* background: pdf render or procedural blank */
  useEffect(() => {
    const canvas = bgRef.current;
    if (!canvas) return;
    const renderScale = backingDpr() * zoom;
    let stale = false;
    if (page.background.type === "blank") {
      drawBlankBackground(canvas, page, page.background.style, renderScale);
    } else {
      const { docId, page: pdfPage } = page.background;
      void getPdf(docId)
        .then((pdf) => {
          if (!stale) return pdf.renderTo(canvas, pdfPage, renderScale);
        })
        .catch((err) => console.error("[page] pdf render failed", err));
    }
    return () => {
      stale = true;
    };
  }, [page, page.background, zoom]);

  /* Selectable text over the PDF raster.
   *
   * pdf.js paints the page as pixels, so the words are not in the DOM at all
   * and nothing is selectable. This lays transparent positioned spans on top
   * so the browser's own selection picks them up.
   *
   * NOTE the scale. The background canvas renders at backingDpr() * zoom and
   * is then CSS-stretched into the page box, which is fine for a raster. The
   * text layer is positioned in CSS pixels, so it must use `scale`
   * (cssW / page.w). Using the canvas scale would put every span off its glyph
   * and land selection highlights in the wrong place, because cssW comes from
   * the container width rather than page.w * zoom.
   *
   * Cancellation is mandatory rather than hygiene: render() is async and this
   * re-runs on resize and zoom while the list virtualizes to current page +/-1.
   * An uncancelled render resolves into a container that has since been reused,
   * leaving duplicated invisible spans behind.
   */
  useEffect(() => {
    const host = textRef.current;
    if (!host) return;
    if (page.background.type !== "pdf") {
      host.replaceChildren();
      return;
    }
    const { docId, page: pdfPage } = page.background;
    let stale = false;
    let cancel: (() => void) | null = null;
    void getPdf(docId)
      .then((pdf) => (stale ? null : pdf.textLayerInto(host, pdfPage, scale)))
      .then((c) => {
        cancel = c ?? null;
        if (stale) cancel?.();
      })
      .catch(() => {
        /* A slide with no extractable text (a scanned image) is not an error.
           Selection is simply inert there; never surface it mid-lecture. */
      });
    return () => {
      stale = true;
      cancel?.();
      host.replaceChildren();
    };
  }, [page.background, scale]);

  /* ink engine lifecycle */
  useEffect(() => {
    const canvas = inkRef.current;
    if (!canvas) return;
    const engine = new InkEngine({
      canvas,
      pageW: page.w,
      pageH: page.h,
      getTool: () => {
        const s = useApp.getState();
        const t =
          s.tool === "highlighter" || s.tool === "eraser" ? s.tool : "pen";
        return { tool: t, color: s.penColor, size: s.penSize };
      },
      getRecElapsed: () => useApp.getState().recElapsed,
      onStrokeCommit: (stroke) => {
        const s = useApp.getState();
        const p = s.pages[page.id];
        if (!p) return;
        s.updatePage({ ...p, strokes: [...p.strokes, stroke] });
      },
      onStrokesErased: (ids) => {
        const s = useApp.getState();
        const p = s.pages[page.id];
        if (!p) return;
        const drop = new Set(ids);
        s.updatePage({ ...p, strokes: p.strokes.filter((st) => !drop.has(st.id)) });
      },
    });
    engineRef.current = engine;
    registerEngine(page.id, engine);
    engine.resize(dimsRef.current.cssW, dimsRef.current.cssH, backingDpr());
    engine.setStrokes(strokesRef.current);
    return () => {
      registerEngine(page.id, null);
      engineRef.current = null;
      engine.destroy();
    };
  }, [page.id, page.w, page.h, registerEngine]);

  /* keep engine sized and fed */
  useEffect(() => {
    engineRef.current?.resize(cssW, cssH, backingDpr());
  }, [cssW, cssH]);
  useEffect(() => {
    engineRef.current?.setStrokes(page.strokes);
  }, [page.strokes]);

  /* replay mode: a tap hit-tests strokes + text blocks and jumps the audio
     to the tapped item's tRec. Coordinates go client -> page space with the
     same getBoundingClientRect ratio mapping the ink engine uses, so it stays
     correct under zoom and the CSS pinch transform. Uses click (not
     pointerdown) so touch scrolls over the layer never trigger seeks. */
  const handleReplayClick = (e: ReactMouseEvent<HTMLDivElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const x = ((e.clientX - rect.left) / rect.width) * page.w;
    const y = ((e.clientY - rect.top) / rect.height) * page.h;
    const radius = REPLAY_TAP_RADIUS_CSS * (page.w / rect.width);

    /* Among everything hit, replay from the EARLIEST non-null tRec: when a
       later highlight overlaps the original ink, the tap means the ink. */
    let tRec: number | null = null;
    const hitIds = new Set(hitStrokes(page.strokes, x, y, radius));
    for (const s of page.strokes) {
      if (s.tRec === null || !hitIds.has(s.id)) continue;
      if (tRec === null || s.tRec < tRec) tRec = s.tRec;
    }
    for (const b of page.texts) {
      if (b.tRec === null) continue;
      /* Bounding box; height estimated from explicit lines (soft wraps are
         not counted, so very long wrapped blocks under-measure slightly). */
      const lines = Math.max(1, b.text.split("\n").length);
      const h = b.size * TEXT_LINE_HEIGHT * lines;
      if (
        x >= b.x - radius &&
        x <= b.x + b.w + radius &&
        y >= b.y - radius &&
        y <= b.y + h + radius
      ) {
        if (tRec === null || b.tRec < tRec) tRec = b.tRec;
      }
    }
    if (tRec === null) return; /* nothing hit, or only tRec-null items */

    onReplayTap(tRec);
    setPulse({ x, y, key: Date.now() });
    if (pulseTimer.current !== null) window.clearTimeout(pulseTimer.current);
    pulseTimer.current = window.setTimeout(() => setPulse(null), TAP_PULSE_MS + 50);
  };

  /* text tool: tap places a new block */
  const handlePointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (replayTap) return; /* replay taps never place text blocks */
    const s = useApp.getState();
    if (s.tool !== "text") return;
    if ((e.target as Element).closest(".textblock")) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const x = ((e.clientX - rect.left) / rect.width) * page.w;
    const y = ((e.clientY - rect.top) / rect.height) * page.h;
    const block: TextBlockData = {
      id: crypto.randomUUID(),
      x: Math.max(0, Math.min(x, page.w - 60)),
      y: Math.max(0, Math.min(y, page.h - 24)),
      w: Math.min(240, Math.max(120, page.w - x - 12)),
      size: 14,
      text: "",
      tRec: s.recElapsed,
    };
    const p = s.pages[page.id];
    if (!p) return;
    s.updatePage({ ...p, texts: [...p.texts, block] });
    setEditingText(block.id);
  };

  const commitText = (blockId: string, text: string) => {
    const s = useApp.getState();
    const p = s.pages[page.id];
    if (p) {
      const texts =
        text.trim() === ""
          ? p.texts.filter((t) => t.id !== blockId)
          : p.texts.map((t) => (t.id === blockId ? { ...t, text } : t));
      s.updatePage({ ...p, texts });
    }
    setEditingText(null);
  };

  return (
    <div
      className={"page-wrap" + (tool === "select" ? " selecting" : "")}
      style={{ width: cssW, height: cssH }}
      onPointerDown={handlePointerDown}
    >
      <canvas ref={bgRef} className="page-bg" />
      {/* Between the raster and the ink: selection sits above the picture and
          below the pen. Only interactive in select mode. */}
      <div
        ref={textRef}
        className="text-layer"
        style={{
          pointerEvents: tool === "select" ? "auto" : "none",
          userSelect: tool === "select" ? "text" : "none",
        }}
      />
      <canvas
        ref={inkRef}
        className="ink-layer"
        style={{
          /* An ALLOWLIST, not a denylist. Any tool that is not a drawing tool
             leaves the ink canvas transparent to pointer events, so a future
             tool cannot silently start drawing instead. Safe because InkEngine
             listens on this canvas alone and nothing else. */
          pointerEvents:
            tool === "pen" || tool === "highlighter" || tool === "eraser"
              ? "auto"
              : "none",
        }}
      />
      {page.texts.map((b) => (
        <TextBlock
          key={b.id}
          block={b}
          scale={scale}
          editing={editingText === b.id}
          editable={tool === "text"}
          onEdit={() => setEditingText(b.id)}
          onCommit={(t) => commitText(b.id, t)}
        />
      ))}
      {replayTap && (
        /* Transparent layer ABOVE the ink canvas and text blocks: while
           replay mode is on, every pointer event lands here, so the
           InkEngine (which owns the overlay canvas events) never sees them
           and nothing draws. Touch scrolling still works natively because
           this div keeps touch-action for panning. */
        <div className="replay-tap-layer" onClick={handleReplayClick}>
          {pulse && (
            <div
              key={pulse.key}
              className="tap-pulse"
              style={{ left: pulse.x * scale, top: pulse.y * scale }}
            />
          )}
        </div>
      )}
    </div>
  );
}

/* ---------- the editor ---------- */

export function NoteEditor() {
  const note = useApp((s) => s.currentNote);
  const pages = useApp((s) => s.pages);
  const classes = useApp((s) => s.classes);
  const closeNote = useApp((s) => s.closeNote);
  const recElapsed = useApp((s) => s.recElapsed);
  const isRecording = recElapsed !== null;

  const [zoom, setZoomRaw] = useState(1);
  const [currentIdx, setCurrentIdx] = useState(0);
  const [containerW, setContainerW] = useState(0);
  const [pickerOpen, setPickerOpen] = useState(false);
  /* v1.10 split pane: lecture materials left, a real word processor right,
     replacing the Word window Pat had been keeping beside NoteDawg.
     Laptop only for now, by his call. The threshold is deliberately generous:
     below it there is not enough width for slides and a document to both be
     usable, and cramming them makes both worse than either alone. */
  const [wide, setWide] = useState(() => window.innerWidth >= 1180);
  const [splitOn, setSplitOn] = useState(false);
  const [materialsOn, setMaterialsOn] = useState(false);
  /* Full width hides the slides entirely. A word processor's ribbon does
     not fit in half a laptop screen, so the split is a reading posture and
     this is a writing one. */
  const [padFull, setPadFull] = useState(false);
  /* PUP lives in the header now, so the editor owns its open state and
     its unread count. Nothing floats over the pages. */
  const [pupOpen, setPupOpen] = useState(false);
  const [pupCount, setPupCount] = useState(0);
  const [pupAllowed, setPupAllowed] = useState(false);
  /* Divider position as a percentage of the split width, remembered across
     sessions: where someone puts the divider is a working preference, and
     re-dragging it every lecture would be its own small annoyance. */
  const [splitPct, setSplitPct] = useState(() => {
    const saved = Number(localStorage.getItem("nd_split_pct"));
    return Number.isFinite(saved) && saved >= 25 && saved <= 80 ? saved : 55;
  });
  const draggingRef = useRef(false);
  const splitRef = useRef<HTMLDivElement>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [recordings, setRecordings] = useState<RecordingMeta[]>([]);
  const [replayOn, setReplayOn] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const enginesRef = useRef(new Map<string, InkEngine>());
  const replayCtlRef = useRef<ReplayControl | null>(null);

  const setZoom = (z: number) => setZoomRaw(clampZoom(z));
  const noteId = note?.id ?? null;

  /* Fetch the note's recordings on open (failures silently leave replay
     hidden), and free the cached audio object URLs when the note closes. */
  useEffect(() => {
    if (!noteId) return;
    let stale = false;
    setRecordings([]);
    setReplayOn(false);
    api
      .getNoteRecordings(noteId)
      .then((recs) => {
        if (stale) return;
        recs.sort((a, b) => b.startedAt - a.startedAt); /* newest first */
        setRecordings(recs);
      })
      .catch(() => {
        /* offline or old server: replay simply is not offered */
      });
    return () => {
      stale = true;
      revokeRecordingUrls();
    };
  }, [noteId]);

  /* Replay is unavailable while a LectureRecorder is actively recording. */
  useEffect(() => {
    if (isRecording) setReplayOn(false);
  }, [isRecording]);

  const handleReplayTap = useCallback((tRec: number) => {
    replayCtlRef.current?.seekPlay(Math.max(0, tRec - REPLAY_LEAD_SEC));
  }, []);

  const registerEngine = useCallback((id: string, engine: InkEngine | null) => {
    if (engine) enginesRef.current.set(id, engine);
    else enginesRef.current.delete(id);
  }, []);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast(null), 5000);
  }, []);

  /* Divider drag. Listeners live on window, not the handle, so the drag
     survives the pointer leaving the 6px strip, which is most of a drag. */
  useEffect(() => {
    const onMove = (e: PointerEvent) => {
      if (!draggingRef.current) return;
      const host = splitRef.current;
      if (!host) return;
      const r = host.getBoundingClientRect();
      const pct = ((e.clientX - r.left) / r.width) * 100;
      /* Clamped so neither side can be dragged away entirely: a pane you
         cannot get back is a trap, not a feature. */
      setSplitPct(Math.min(80, Math.max(25, pct)));
    };
    const onUp = () => {
      if (!draggingRef.current) return;
      draggingRef.current = false;
      document.body.style.userSelect = "";
      document.body.style.cursor = "";
      try {
        localStorage.setItem("nd_split_pct", String(Math.round(splitPct)));
      } catch {
        /* private mode: the divider simply will not be remembered */
      }
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
  }, [splitPct]);

  /* Track whether there is room for the split at all. Collapsing it on a
     narrow window is not a preference, it is the difference between a usable
     document pane and two unusable ones. */
  useEffect(() => {
    const onResize = () => setWide(window.innerWidth >= 1180);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  /* measure the scroll container */
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setContainerW(el.clientWidth));
    ro.observe(el);
    setContainerW(el.clientWidth);
    return () => ro.disconnect();
  }, []);

  /* manual finger-pan: the ink overlay has touch-action none, so touches
     that start on it will not scroll natively; translate them into scroll */
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    let lastY: number | null = null;
    const avgY = (touches: TouchList) => {
      let y = 0;
      for (let i = 0; i < touches.length; i++) y += touches[i].clientY;
      return y / touches.length;
    };
    const onInk = (t: EventTarget | null) =>
      t instanceof Element && t.closest(".ink-layer") !== null;
    const start = (e: TouchEvent) => {
      if (onInk(e.target)) lastY = avgY(e.touches);
    };
    const move = (e: TouchEvent) => {
      if (lastY === null) return;
      const y = avgY(e.touches);
      el.scrollTop += lastY - y;
      lastY = y;
    };
    const end = (e: TouchEvent) => {
      lastY = e.touches.length > 0 ? avgY(e.touches) : null;
    };
    el.addEventListener("touchstart", start, { passive: true });
    el.addEventListener("touchmove", move, { passive: true });
    el.addEventListener("touchend", end, { passive: true });
    el.addEventListener("touchcancel", end, { passive: true });
    return () => {
      el.removeEventListener("touchstart", start);
      el.removeEventListener("touchmove", move);
      el.removeEventListener("touchend", end);
      el.removeEventListener("touchcancel", end);
    };
  }, []);

  /* page layout: tops/heights for virtualization and placeholders */
  const layout = useMemo(() => {
    if (!note || containerW <= 0) {
      return { w: 0, tops: [] as number[], heights: [] as number[], total: 0 };
    }
    const baseW = Math.min(containerW - H_PAD * 2, MAX_PAGE_CSS_W);
    const w = Math.max(120, baseW * zoom);
    const tops: number[] = [];
    const heights: number[] = [];
    let y = PAGE_GAP;
    for (const pid of note.pageIds) {
      const p = pages[pid];
      const h = w * (p ? p.h / p.w : 792 / 612);
      tops.push(y);
      heights.push(h);
      y += h + PAGE_GAP;
    }
    return { w, tops, heights, total: y };
  }, [note, pages, containerW, zoom]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const mid = el.scrollTop + el.clientHeight / 2;
    let idx = 0;
    for (let i = 0; i < layout.tops.length; i++) {
      if (layout.tops[i] <= mid) idx = i;
      else break;
    }
    setCurrentIdx(idx);
  };

  const handleUndo = () => {
    if (!note) return;
    const pageId = note.pageIds[currentIdx];
    if (!pageId) return;
    const engine = enginesRef.current.get(pageId);
    if (!engine) return;
    const removed = engine.undo();
    if (!removed) return;
    const s = useApp.getState();
    const p = s.pages[pageId];
    if (!p) return;
    s.updatePage({ ...p, strokes: p.strokes.filter((st) => st.id !== removed.id) });
  };

  const handleAddPage = () => {
    void useApp
      .getState()
      .addPage(currentIdx)
      .catch((err) => {
        showToast(
          "Could not add a page (adding pages needs a connection): " +
            (err instanceof Error ? err.message : String(err))
        );
      });
  };

  if (!note) return null;

  const cls = classes.find((c) => c.id === note.classId) ?? null;

  return (
    <div className="editor">
      <header className="editor-header">
        <button className="btn ghost" onClick={closeNote}>
          Back
        </button>
        <div className="editor-title">
          <strong>{note.title}</strong>
          <span className="dim">
            Page {Math.min(currentIdx + 1, note.pageIds.length)} of {note.pageIds.length}
          </span>
        </div>
        {wide && (
          <div className="split-group">
            <button
              className={"btn ghost" + (materialsOn ? " active" : "")}
              onClick={() => setMaterialsOn((v) => !v)}
              title="Everything tied to this class: slides, documents, Canvas, past notes"
            >
              Materials
            </button>
            <button
              className={"btn ghost" + (splitOn ? " active" : "")}
              onClick={() => setSplitOn((v) => !v)}
              title="Open a typing scratchpad beside the slides"
            >
              Scratchpad
            </button>
          </div>
        )}
        <div className="zoom-group">
          {ZOOMS.map((o) => (
            <button
              key={o.label}
              className={"btn ghost" + (zoom === o.z ? " active" : "")}
              onClick={() => setZoom(o.z)}
            >
              {o.label}
            </button>
          ))}
        </div>
        {/* Recording lives in the header, never in the scrollable toolbar:
            it must be visible the second Pat sits down in a lecture. */}
        <div className="record-slot">
          {recordings.length > 0 && (
            <button
              className={"tool-btn replay-toggle" + (replayOn ? " active" : "")}
              onClick={() => setReplayOn((v) => !v)}
              disabled={isRecording}
              title={
                isRecording
                  ? "Replay is unavailable while recording"
                  : "Tap your notes to replay the lecture audio"
              }
            >
              Replay
            </button>
          )}
          {cls ? (
            <RecordBar
              note={note}
              cls={cls}
              pupAllowed={pupAllowed}
              pupCount={pupCount}
              onOpenPup={() => setPupOpen(true)}
            />
          ) : null}
        </div>
      </header>

      <div
        ref={splitRef}
        className={
          "editor-split" +
          (splitOn && wide ? " on" : "") +
          (splitOn && wide && padFull ? " pad-full" : "")
        }
      >
        {materialsOn && wide && (
          <MaterialsDrawer
            noteId={note.id}
            onClose={() => setMaterialsOn(false)}
          />
        )}

      {/* The slides and their tools are one column. The toolbar belongs to the
          pages, not to the window, so it must not stretch under the document
          pane where none of its controls apply. */}
      <div
        className="page-column"
        style={splitOn && wide && !padFull ? { flex: `0 0 ${splitPct}%` } : undefined}
      >
      <div className="page-scroller" ref={scrollRef} onScroll={handleScroll}>
        {layout.w > 0 && (
          <div className="page-stack" style={{ height: layout.total }}>
            {note.pageIds.map((pid, i) => {
              const p = pages[pid];
              const style: CSSProperties = {
                position: "absolute",
                top: layout.tops[i],
                left: "50%",
                transform: "translateX(-50%)",
                width: layout.w,
                height: layout.heights[i],
              };
              if (!p || Math.abs(i - currentIdx) > 1) {
                return (
                  <div key={pid} className="page-placeholder" style={style}>
                    {i + 1}
                  </div>
                );
              }
              return (
                <div key={pid} style={style}>
                  <PageView
                    page={p}
                    cssW={layout.w}
                    zoom={zoom}
                    replayTap={replayOn}
                    onReplayTap={handleReplayTap}
                    registerEngine={registerEngine}
                  />
                </div>
              );
            })}
          </div>
        )}
      </div>

        {replayOn && recordings.length > 0 && (
          <ReplayBar recordings={recordings} controlRef={replayCtlRef} />
        )}

        <Toolbar
          onUndo={handleUndo}
          onAddPage={handleAddPage}
          onImport={() => setPickerOpen(true)}
          feedbackSlot={<FeedbackButton inline />}
        />
      </div>

        {splitOn && wide && !padFull && (
          <div
            className="split-divider"
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize the slides and scratchpad"
            title="Drag to resize. Double click to reset."
            onPointerDown={(e) => {
              draggingRef.current = true;
              document.body.style.userSelect = "none";
              document.body.style.cursor = "col-resize";
              e.preventDefault();
            }}
            onDoubleClick={() => {
              setSplitPct(55);
              try {
                localStorage.setItem("nd_split_pct", "55");
              } catch {
                /* nothing to do */
              }
            }}
          />
        )}

        {splitOn && wide && (
          <ScratchpadPane
            noteId={note.id}
            full={padFull}
            onToggleFull={() => setPadFull((v) => !v)}
          />
        )}
      </div>

      <PupPanel
        noteId={note.id}
        classId={note.classId}
        open={pupOpen}
        onClose={() => setPupOpen(false)}
        onCount={setPupCount}
        onAllowed={setPupAllowed}
      />

      {toast && <div className="editor-toast">{toast}</div>}

      {pickerOpen && (
        <DocPicker
          classId={note.classId}
          noteId={note.id}
          onClose={() => setPickerOpen(false)}
          onImported={() => {
            setPickerOpen(false);
            void useApp.getState().openNote(note.id);
          }}
        />
      )}
    </div>
  );
}
