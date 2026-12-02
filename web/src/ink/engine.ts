// NoteDawg ink engine. Pure TypeScript, no React. Owns the ink overlay canvas
// for one page: live stroke capture from pen/mouse pointer events, committed
// stroke rendering from an offscreen cache canvas, stroke-level erasing, and
// an engine-local undo stack.
//
// Coordinate model: strokes are stored in PAGE coordinates (PDF points).
// The overlay canvas bitmap is CSS size * devicePixelRatio; rendering applies
// a single uniform scale of (cssW / pageW) * dpr. Pointer positions are
// converted through getBoundingClientRect, which also stays correct while the
// view applies a CSS pinch-zoom transform to the page wrapper.

import { getStroke } from "perfect-freehand";
import type { Stroke } from "../types";
import { hitStrokes } from "./eraser";

export interface InkEngineOptions {
  canvas: HTMLCanvasElement;          // overlay canvas, page coordinate space
  pageW: number; pageH: number;       // PDF points
  getTool(): { tool: "pen" | "highlighter" | "eraser"; color: string; size: number };
  getRecElapsed(): number | null;     // seconds into active recording, or null
  onStrokeCommit(s: Stroke): void;    // called when a stroke finishes
  onStrokesErased(ids: string[]): void;
}

const HIGHLIGHTER_ALPHA = 0.4;
const HIGHLIGHTER_WIDTH_MULT = 2.5;
const ERASER_RADIUS_MULT = 3;
const ERASE_PREVIEW_ALPHA = 0.25;
const ERASE_PREVIEW_COLOR = "#8a9099";
const DEFAULT_PRESSURE = 0.5;

type PagePoint = [number, number, number];

interface LiveStroke {
  tool: "pen" | "highlighter";
  color: string;
  size: number;
  pts: PagePoint[];
  t0: number;
  tRec: number | null;
}

function newStrokeId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function outlineOptions(tool: "pen" | "highlighter", size: number) {
  return {
    size: tool === "highlighter" ? size * HIGHLIGHTER_WIDTH_MULT : size,
    thinning: tool === "highlighter" ? 0 : 0.5,
    smoothing: 0.5,
    streamline: 0.5,
    simulatePressure: false,
  };
}

/** Builds a filled Path2D from a perfect-freehand outline polygon. */
function outlineToPath(outline: number[][]): Path2D {
  const path = new Path2D();
  if (outline.length === 0) return path;
  if (outline.length < 3) {
    const p = outline[0]!;
    path.arc(p[0]!, p[1]!, 0.5, 0, Math.PI * 2);
    return path;
  }
  const first = outline[0]!;
  path.moveTo(first[0]!, first[1]!);
  for (let i = 1; i < outline.length; i++) {
    const a = outline[i]!;
    const b = outline[(i + 1) % outline.length]!;
    path.quadraticCurveTo(a[0]!, a[1]!, (a[0]! + b[0]!) / 2, (a[1]! + b[1]!) / 2);
  }
  path.closePath();
  return path;
}

export class InkEngine {
  private readonly opts: InkEngineOptions;
  private readonly canvas: HTMLCanvasElement;
  private readonly ctx: CanvasRenderingContext2D;
  private readonly cache: HTMLCanvasElement;
  private readonly cacheCtx: CanvasRenderingContext2D;

  private cssW: number;
  private cssH: number;
  private dpr: number;

  // Engine-local copy of the committed strokes (refs shared with the model;
  // the engine never mutates a Stroke object, only its own array).
  private strokes: Stroke[] = [];
  private undoStack: string[] = [];

  private live: LiveStroke | null = null;
  private pendingPts: PagePoint[] = [];
  private erasing = false;
  private eraserRadius = 0;
  private pendingErased = new Set<string>();

  private activePointer: number | null = null;
  private raf: number | null = null;
  private destroyed = false;

  constructor(opts: InkEngineOptions) {
    this.opts = opts;
    this.canvas = opts.canvas;

    /* NOT desynchronized.
     *
     * `{ desynchronized: true }` is the low-latency stylus hint, and it was
     * here for pen feel. On Pat's laptop (Edge/Chromium) it promotes this
     * canvas to its own hardware overlay plane, which composites as OPAQUE:
     * the page paper, the blank-page fill and the rendered PDF all sit beneath
     * this layer and were completely hidden, so every page showed as solid
     * black while the ink drawn into this canvas stayed visible. Reported from
     * in the Windows Chromium client.
     *
     * Correct pages beat a few milliseconds of ink latency. Do not re-add this
     * flag without testing on a real page with a visible background first.
     */
    const ctx = this.canvas.getContext("2d");
    if (!ctx) throw new Error("InkEngine: 2d context unavailable");
    this.ctx = ctx;

    this.cache = document.createElement("canvas");
    const cacheCtx = this.cache.getContext("2d");
    if (!cacheCtx) throw new Error("InkEngine: cache 2d context unavailable");
    this.cacheCtx = cacheCtx;

    this.dpr = window.devicePixelRatio || 1;
    this.cssW = this.canvas.clientWidth > 0 ? this.canvas.clientWidth : opts.pageW;
    this.cssH = this.canvas.clientHeight > 0 ? this.canvas.clientHeight : opts.pageH;
    this.applyBitmapSize();

    this.canvas.addEventListener("pointerdown", this.onPointerDown);
    this.canvas.addEventListener("pointermove", this.onPointerMove);
    this.canvas.addEventListener("pointerup", this.onPointerUp);
    this.canvas.addEventListener("pointercancel", this.onPointerCancel);
  }

  /** Full redraw from the model. The engine keeps its own array copy. */
  setStrokes(strokes: Stroke[]): void {
    this.strokes = strokes.slice();
    this.renderCache();
    this.blit();
  }

  resize(cssW: number, cssH: number, dpr: number): void {
    this.cssW = cssW;
    this.cssH = cssH;
    this.dpr = dpr;
    this.applyBitmapSize();
    this.renderCache();
    this.blit();
  }

  /**
   * Removes the most recently committed stroke from the engine's internal
   * copy, re-renders, and returns it. The caller owns model updates. Ids no
   * longer present (for example already erased) are skipped.
   */
  undo(): Stroke | null {
    while (this.undoStack.length > 0) {
      const id = this.undoStack.pop()!;
      const idx = this.strokes.findIndex((s) => s.id === id);
      if (idx >= 0) {
        const [removed] = this.strokes.splice(idx, 1);
        this.renderCache();
        this.blit();
        return removed ?? null;
      }
    }
    return null;
  }

  destroy(): void {
    this.destroyed = true;
    if (this.raf !== null) {
      cancelAnimationFrame(this.raf);
      this.raf = null;
    }
    if (this.activePointer !== null) {
      try {
        this.canvas.releasePointerCapture(this.activePointer);
      } catch {
        // pointer already gone
      }
      this.activePointer = null;
    }
    this.canvas.removeEventListener("pointerdown", this.onPointerDown);
    this.canvas.removeEventListener("pointermove", this.onPointerMove);
    this.canvas.removeEventListener("pointerup", this.onPointerUp);
    this.canvas.removeEventListener("pointercancel", this.onPointerCancel);
    this.live = null;
    this.pendingPts = [];
    this.pendingErased.clear();
    this.erasing = false;
  }

  // ------------------------------------------------------------------
  // Pointer handling
  // ------------------------------------------------------------------

  private onPointerDown = (e: PointerEvent): void => {
    if (this.destroyed) return;
    // Touch is ignored entirely; the view uses it for panning and zooming.
    if (e.pointerType === "touch") return;
    if (this.activePointer !== null) return;

    const pt = this.toPage(e);
    if (!pt) return;

    this.activePointer = e.pointerId;
    try {
      this.canvas.setPointerCapture(e.pointerId);
    } catch {
      // capture can fail if the pointer is already gone; keep going
    }
    e.preventDefault();

    const t = this.opts.getTool();
    if (t.tool === "eraser") {
      this.erasing = true;
      this.eraserRadius = t.size * ERASER_RADIUS_MULT;
      this.pendingErased.clear();
      this.eraseAt(pt[0], pt[1]);
      return;
    }

    this.live = {
      tool: t.tool,
      color: t.color,
      size: t.size,
      pts: [pt],
      t0: Date.now(),
      tRec: this.opts.getRecElapsed(),
    };
    this.scheduleFrame();
  };

  private onPointerMove = (e: PointerEvent): void => {
    if (this.destroyed) return;
    if (e.pointerId !== this.activePointer) return;

    const events = this.coalesced(e);
    if (this.erasing) {
      for (const ev of events) {
        const pt = this.toPage(ev);
        if (pt) this.eraseAt(pt[0], pt[1]);
      }
      return;
    }
    if (this.live) {
      for (const ev of events) {
        const pt = this.toPage(ev);
        if (pt) this.pendingPts.push(pt);
      }
      this.scheduleFrame();
    }
  };

  private onPointerUp = (e: PointerEvent): void => {
    if (e.pointerId !== this.activePointer) return;
    this.finishPointer(true);
  };

  private onPointerCancel = (e: PointerEvent): void => {
    if (e.pointerId !== this.activePointer) return;
    // Commit what the user already saw: a stroke with real extent is kept,
    // a bare tap that got cancelled by a system gesture is discarded.
    const havePts = this.live !== null && this.live.pts.length + this.pendingPts.length >= 2;
    this.finishPointer(havePts);
  };

  private finishPointer(commitStroke: boolean): void {
    if (this.activePointer !== null) {
      try {
        this.canvas.releasePointerCapture(this.activePointer);
      } catch {
        // already released
      }
      this.activePointer = null;
    }

    if (this.erasing) {
      this.erasing = false;
      const ids = Array.from(this.pendingErased);
      this.pendingErased.clear();
      if (ids.length > 0) {
        const idSet = new Set(ids);
        this.strokes = this.strokes.filter((s) => !idSet.has(s.id));
        this.renderCache();
        this.blit();
        this.opts.onStrokesErased(ids);
      }
      return;
    }

    const live = this.live;
    this.live = null;
    if (!live) return;

    if (this.pendingPts.length > 0) {
      live.pts.push(...this.pendingPts);
      this.pendingPts = [];
    }

    if (commitStroke && live.pts.length >= 1 && !this.destroyed) {
      const stroke: Stroke = {
        id: newStrokeId(),
        tool: live.tool,
        color: live.color,
        size: live.size,
        pts: live.pts,
        t0: live.t0,
        tRec: live.tRec,
      };
      this.strokes.push(stroke);
      this.undoStack.push(stroke.id);
      this.renderCache();
      this.blit();
      this.opts.onStrokeCommit(stroke);
    } else {
      // Discarded stroke: clear any live remnants from the canvas.
      this.blit();
    }
  }

  private coalesced(e: PointerEvent): PointerEvent[] {
    if (typeof e.getCoalescedEvents === "function") {
      const list = e.getCoalescedEvents();
      if (list.length > 0) return list;
    }
    return [e];
  }

  private toPage(e: PointerEvent): PagePoint | null {
    const rect = this.canvas.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const x = ((e.clientX - rect.left) / rect.width) * this.opts.pageW;
    const y = ((e.clientY - rect.top) / rect.height) * this.opts.pageH;
    const pressure = e.pressure > 0 ? e.pressure : DEFAULT_PRESSURE;
    return [x, y, pressure];
  }

  private eraseAt(x: number, y: number): void {
    const hits = hitStrokes(this.strokes, x, y, this.eraserRadius);
    let changed = false;
    for (const id of hits) {
      if (!this.pendingErased.has(id)) {
        this.pendingErased.add(id);
        changed = true;
      }
    }
    if (changed) {
      this.renderCache();
      this.scheduleFrame();
    }
  }

  // ------------------------------------------------------------------
  // Rendering
  // ------------------------------------------------------------------

  private applyBitmapSize(): void {
    const w = Math.max(1, Math.round(this.cssW * this.dpr));
    const h = Math.max(1, Math.round(this.cssH * this.dpr));
    this.canvas.width = w;
    this.canvas.height = h;
    this.cache.width = w;
    this.cache.height = h;
  }

  private pageScale(): number {
    return (this.cssW / this.opts.pageW) * this.dpr;
  }

  /** Re-renders every committed stroke onto the offscreen cache canvas. */
  private renderCache(): void {
    const c = this.cacheCtx;
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, this.cache.width, this.cache.height);
    const k = this.pageScale();
    c.setTransform(k, 0, 0, k, 0, 0);
    for (const s of this.strokes) {
      this.paintStroke(c, s.tool, s.color, s.size, s.pts, this.pendingErased.has(s.id));
    }
  }

  /** Blits the cache to the visible canvas and draws the live stroke over it. */
  private blit(): void {
    const c = this.ctx;
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, this.canvas.width, this.canvas.height);
    c.drawImage(this.cache, 0, 0);
    const live = this.live;
    if (live && live.pts.length > 0) {
      const k = this.pageScale();
      c.setTransform(k, 0, 0, k, 0, 0);
      this.paintStroke(c, live.tool, live.color, live.size, live.pts, false);
      c.setTransform(1, 0, 0, 1, 0, 0);
    }
  }

  private paintStroke(
    c: CanvasRenderingContext2D,
    tool: "pen" | "highlighter",
    color: string,
    size: number,
    pts: PagePoint[],
    erasePreview: boolean
  ): void {
    if (pts.length === 0) return;
    const outline = getStroke(pts, outlineOptions(tool, size));
    const path = outlineToPath(outline);
    c.save();
    if (erasePreview) {
      c.globalAlpha = ERASE_PREVIEW_ALPHA;
      c.fillStyle = ERASE_PREVIEW_COLOR;
    } else {
      c.globalAlpha = tool === "highlighter" ? HIGHLIGHTER_ALPHA : 1;
      c.fillStyle = color;
    }
    c.fill(path);
    c.restore();
  }

  private scheduleFrame(): void {
    if (this.raf !== null) return;
    this.raf = requestAnimationFrame(() => {
      this.raf = null;
      if (this.destroyed) return;
      if (this.live && this.pendingPts.length > 0) {
        this.live.pts.push(...this.pendingPts);
        this.pendingPts = [];
      }
      this.blit();
    });
  }
}
