/*
 * Shared PdfDoc cache: one open PdfDoc per docId, blob cached in IndexedDB
 * ("docblobs") so decks render offline after a pull or first view.
 */
import { PdfDoc } from "../pdf/pdfDoc";
import { db } from "../store/db";
import { apiFetch } from "../api/client";

const cache = new Map<string, Promise<PdfDoc>>();

export function getPdf(docId: string): Promise<PdfDoc> {
  let p = cache.get(docId);
  if (!p) {
    p = (async () => {
      const d = await db;
      let buf = (await d.get("docblobs", docId)) as ArrayBuffer | undefined;
      if (!buf) {
        const res = await apiFetch(`/api/docs/${docId}.pdf`);
        if (!res.ok) throw new Error(`pdf download failed (HTTP ${res.status})`);
        buf = await res.arrayBuffer();
        await d.put("docblobs", buf, docId);
      }
      /* pdf.js transfers the buffer to its worker, so hand it a copy and
         keep the cached original intact. */
      return PdfDoc.open(buf.slice(0));
    })();
    cache.set(docId, p);
    p.catch(() => cache.delete(docId));
  }
  return p;
}

export async function cacheDocBlob(docId: string, data: ArrayBuffer): Promise<void> {
  const d = await db;
  await d.put("docblobs", data, docId);
}
