/*
 * DocPicker: list the class's PDF decks (network, cached to idb, idb when
 * offline), import one into the current note (page sizes extracted client
 * side via PdfDoc, per API-CONTRACT), and upload a new PDF.
 */
import { useEffect, useRef, useState } from "react";
import { PdfDoc } from "../pdf/pdfDoc";
import { api } from "../api/client";
import { db } from "../store/db";
import { cacheDocBlob, getPdf } from "../lib/pdfCache";
import type { DocMeta } from "../types";

interface DocPickerProps {
  classId: string;
  noteId: string;
  onClose(): void;
  onImported(): void;
}

export function DocPicker({ classId, noteId, onClose, onImported }: DocPickerProps) {
  const [docs, setDocs] = useState<DocMeta[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let stale = false;
    (async () => {
      try {
        const list = await api.getDocs(classId);
        const d = await db;
        for (const doc of list) await d.put("docs", doc);
        if (!stale) setDocs(list);
      } catch {
        const d = await db;
        const cached = ((await d.getAll("docs")) as DocMeta[]).filter(
          (x) => x.classId === classId
        );
        if (!stale) setDocs(cached);
      }
    })();
    return () => {
      stale = true;
    };
  }, [classId]);

  const importDoc = async (doc: DocMeta) => {
    setBusy(doc.id);
    setError(null);
    try {
      const pdf = await getPdf(doc.id);
      const pageSizes: [number, number][] = [];
      for (let p = 1; p <= pdf.numPages; p++) {
        const info = pdf.pageInfo(p);
        pageSizes.push([info.w, info.h]);
      }
      await api.importDoc(noteId, doc.id, pdf.numPages, pageSizes);
      onImported();
    } catch (err) {
      setError(
        "Import failed: " + (err instanceof Error ? err.message : String(err))
      );
    } finally {
      setBusy(null);
    }
  };

  const upload = async (file: File) => {
    setBusy("upload");
    setError(null);
    try {
      const buf = await file.arrayBuffer();
      /* pdf.js may detach the buffer it is given, so probe with a copy */
      const probe = await PdfDoc.open(buf.slice(0));
      const pageCount = probe.numPages;
      probe.destroy();
      const meta = await api.uploadDoc(classId, file.name, pageCount, buf.slice(0));
      await cacheDocBlob(meta.id, buf);
      const d = await db;
      await d.put("docs", meta);
      setDocs((prev) => (prev ? [meta, ...prev] : [meta]));
    } catch (err) {
      setError(
        "Upload failed: " + (err instanceof Error ? err.message : String(err))
      );
    } finally {
      setBusy(null);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h2>Import a PDF deck</h2>
          <button className="btn ghost" onClick={onClose}>
            Close
          </button>
        </div>

        <div className="doc-upload-row">
          <input
            ref={fileRef}
            type="file"
            accept="application/pdf,.pdf"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void upload(f);
            }}
          />
          {busy === "upload" && <span className="dim">Uploading...</span>}
        </div>

        {error && <p className="error-line">{error}</p>}

        {docs === null && <p className="dim">Loading documents...</p>}
        {docs !== null && docs.length === 0 && (
          <p className="dim">No PDFs in this class yet. Upload one above.</p>
        )}
        {docs !== null &&
          docs.map((doc) => (
            <div className="doc-row" key={doc.id}>
              <div className="doc-info">
                <span className="doc-name">{doc.name}</span>
                <span className="doc-meta">
                  {doc.pages} pages, {Math.max(1, Math.round(doc.bytes / 1024))} KB
                </span>
              </div>
              <button
                className="btn primary"
                disabled={busy !== null}
                onClick={() => void importDoc(doc)}
              >
                {busy === doc.id ? "Importing..." : "Import"}
              </button>
            </div>
          ))}
      </div>
    </div>
  );
}
