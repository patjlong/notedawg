// NoteDawg PDF wrapper over pdfjs-dist v4. Pure TypeScript, no React.
// Uses the legacy build for iPad Safari / WebView2 compatibility. The worker
// is bundled by Vite via a ?url asset import and registered exactly once.

import {
  getDocument,
  GlobalWorkerOptions,
  TextLayer,
} from "pdfjs-dist/legacy/build/pdf.mjs";
import type { PDFDocumentProxy, PDFPageProxy } from "pdfjs-dist";
// Vite resolves ?url imports to the emitted asset URL at build time. The
// ts-ignore keeps this file compiling even before vite/client ambient types
// are wired into tsconfig (the tsconfig is owned by another module).
// @ts-ignore - Vite asset query import
import workerUrl from "pdfjs-dist/legacy/build/pdf.worker.mjs?url";

if (!GlobalWorkerOptions.workerSrc) {
  GlobalWorkerOptions.workerSrc = workerUrl;
}

export interface PdfPageInfo { w: number; h: number }  // PDF points

/** Structural view of pdf.js RenderTask, enough to cancel and await it. */
interface InFlightRender {
  promise: Promise<void>;
  cancel(): void;
}

function isRenderCancelled(err: unknown): boolean {
  // pdf.js exception classes do not reliably extend Error, so match by name.
  // Two different names matter: a cancelled page render throws
  // RenderingCancelledException, while TextLayer.cancel() rejects with
  // AbortException. Both are ordinary outcomes of switching page or zoom, not
  // failures, and neither should surface to the user mid-lecture.
  const name =
    typeof err === "object" && err !== null
      ? (err as { name?: unknown }).name
      : undefined;
  return name === "RenderingCancelledException" || name === "AbortException";
}

/** Paper tone, matched to drawBlankBackground in NoteEditor. */
const PAPER = "#fbfbf8";

export class PdfDoc {
  readonly numPages: number;

  private readonly doc: PDFDocumentProxy;
  private readonly pages: PDFPageProxy[];
  private readonly infos: PdfPageInfo[];

  // Per-canvas render bookkeeping: the in-flight task (for cancellation),
  // a serialization chain (pdf.js forbids overlapping renders on one canvas),
  // and a sequence number so superseded queued renders become no-ops.
  private readonly tasks = new WeakMap<HTMLCanvasElement, InFlightRender>();
  private readonly chains = new WeakMap<HTMLCanvasElement, Promise<void>>();
  private readonly seqs = new WeakMap<HTMLCanvasElement, number>();

  private destroyed = false;

  private constructor(doc: PDFDocumentProxy, pages: PDFPageProxy[], infos: PdfPageInfo[]) {
    this.doc = doc;
    this.pages = pages;
    this.infos = infos;
    this.numPages = doc.numPages;
  }

  static async open(data: ArrayBuffer): Promise<PdfDoc> {
    // Copy the buffer: pdf.js transfers its input to the worker, which would
    // detach the caller's ArrayBuffer (the caller may still need it, for
    // example to store the blob in IndexedDB).
    const doc = await getDocument({ data: new Uint8Array(data.slice(0)) }).promise;
    const pages = await Promise.all(
      Array.from({ length: doc.numPages }, (_, i) => doc.getPage(i + 1))
    );
    const infos = pages.map((p) => {
      const vp = p.getViewport({ scale: 1 });
      return { w: vp.width, h: vp.height };
    });
    return new PdfDoc(doc, pages, infos);
  }

  /** Page size in PDF points. `page` is 1-based. */
  pageInfo(page: number): PdfPageInfo {
    const info = this.infos[page - 1];
    if (!info) {
      throw new RangeError(`PdfDoc.pageInfo: page ${page} out of range 1..${this.numPages}`);
    }
    return info;
  }

  /**
   * Renders `page` (1-based) into `canvas` at `scale`, sizing the canvas
   * bitmap to the scaled viewport. Any in-flight render targeting the same
   * canvas is cancelled first; rapid repeated calls resolve with the last
   * requested render winning.
   */
  async renderTo(canvas: HTMLCanvasElement, page: number, scale: number): Promise<void> {
    if (this.destroyed) throw new Error("PdfDoc.renderTo: document destroyed");
    const proxy = this.pages[page - 1];
    if (!proxy) {
      throw new RangeError(`PdfDoc.renderTo: page ${page} out of range 1..${this.numPages}`);
    }

    const seq = (this.seqs.get(canvas) ?? 0) + 1;
    this.seqs.set(canvas, seq);

    const inFlight = this.tasks.get(canvas);
    if (inFlight) inFlight.cancel();

    const run = async (): Promise<void> => {
      // A newer renderTo for this canvas superseded us while queued.
      if (this.destroyed || this.seqs.get(canvas) !== seq) return;

      const viewport = proxy.getViewport({ scale });
      canvas.width = Math.max(1, Math.floor(viewport.width));
      canvas.height = Math.max(1, Math.floor(viewport.height));
      const ctx = canvas.getContext("2d");
      if (!ctx) throw new Error("PdfDoc.renderTo: 2d context unavailable");

      /* Paint the paper before pdf.js draws.
       *
       * A PDF does not carry its own white background: the page is assumed to
       * be paper and the viewer supplies it. Rendering onto a fresh (therefore
       * transparent) canvas leaves the slide's black text sitting on whatever
       * is behind it, which in this app is the dark editor surface, so every
       * imported page reads as solid black. pdf.js's own viewer fills first for
       * the same reason.
       *
       * Same tone as drawBlankBackground so an imported page and a blank page
       * are visibly the same paper stock. Setting canvas.width above already
       * cleared the bitmap, so this must come after it.
       */
      ctx.fillStyle = PAPER;
      ctx.fillRect(0, 0, canvas.width, canvas.height);

      const task: InFlightRender = proxy.render({ canvasContext: ctx, viewport });
      this.tasks.set(canvas, task);
      try {
        await task.promise;
      } catch (err) {
        if (!isRenderCancelled(err)) throw err;
      } finally {
        if (this.tasks.get(canvas) === task) this.tasks.delete(canvas);
      }
    };

    // Serialize renders per canvas; run regardless of the previous outcome.
    const prevChain = this.chains.get(canvas) ?? Promise.resolve();
    const chain = prevChain.then(run, run);
    this.chains.set(canvas, chain.then(
      () => undefined,
      () => undefined
    ));
    return chain;
  }

  /**
   * Render a selectable text layer for `page` into `container`.
   *
   * pdf.js draws the page as pixels; the words are not in the DOM at all. This
   * lays transparent, absolutely-positioned spans over the canvas so the
   * browser's own selection can pick them up, which is what makes copying a
   * line out of a slide possible.
   *
   * Returns a canceller. Calling it is NOT optional: render() is async and
   * per-page, and this app re-renders on every zoom change while virtualizing
   * to the current page +/-1. An uncancelled render resolves into a container
   * that has since been reused and leaves duplicated, misaligned spans behind.
   *
   * The viewport must be the SAME scale the canvas was rendered at, or the
   * spans sit off the glyphs and selection highlights land in the wrong place.
   */
  async textLayerInto(
    container: HTMLElement,
    page: number,
    scale: number
  ): Promise<() => void> {
    if (this.destroyed) throw new Error("PdfDoc.textLayerInto: document destroyed");
    const proxy = this.pages[page - 1];
    if (!proxy) {
      throw new RangeError(
        `PdfDoc.textLayerInto: page ${page} out of range 1..${this.numPages}`
      );
    }
    container.replaceChildren();
    /* MANDATORY, and silent if missed. The TextLayer constructor writes the
       container's width/height as `calc(var(--scale-factor) * Npx)` and every
       span's font-size the same way, so without this property the whole layer
       computes to invalid CSS and selection lands nowhere. It must be CSS
       pixels per PDF point, which is exactly the same `scale` used for the
       viewport below (cssW / page.w), NOT the canvas's device-pixel scale. */
    container.style.setProperty("--scale-factor", String(scale));
    const layer = new TextLayer({
      textContentSource: proxy.streamTextContent(),
      container,
      viewport: proxy.getViewport({ scale }),
    });
    /* cancel() rejects this promise with AbortException by design, so a
       cancelled render is a normal outcome and must not surface as an error. */
    try {
      await layer.render();
    } catch (err) {
      if (!isRenderCancelled(err)) throw err;
    }
    return () => {
      try {
        layer.cancel();
      } catch {
        /* already finished */
      }
      container.replaceChildren();
    };
  }

  destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    void this.doc.destroy();
  }
}
