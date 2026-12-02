/*
 * FilesView (v1.6, docs/API-CONTRACT.md "class files + desktop editing"):
 * editable office documents per class. Upload, preview, download, and
 * "Edit on desktop" which parks an edit request that the laptop worker picks
 * up - it opens the file in ONLYOFFICE Desktop Editors (or the default Office
 * app when ONLYOFFICE is not installed) and uploads a new version on every
 * save. In-browser and collaborative editing arrive with Document Server.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { OfficeEditor } from "./OfficeEditor";
import { ShareDialog } from "../components/ShareDialog";
import type { ClassInfo, FileMeta } from "../types";

const POLL_MS = 6000;

/* mirrors the server OFFICE_DOC_TYPES map */
const OFFICE_EXTS = new Set([
  "docx", "doc", "odt", "rtf", "txt",
  "xlsx", "xls", "ods", "csv",
  "pptx", "ppt", "odp", "pdf",
]);

function prettySize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function editLabel(f: FileMeta): string | null {
  const status = f.edit?.status;
  if (status === "requested") return "Opening on your laptop...";
  if (status === "opened") return f.edit?.message || "Open on your laptop";
  if (status === "saved") return f.edit?.message || "Saved";
  if (status === "failed") return f.edit?.message || "Could not open";
  return null;
}

export function FilesView({ cls, onBack }: { cls: ClassInfo; onBack: () => void }) {
  const [files, setFiles] = useState<FileMeta[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const [editing, setEditing] = useState<FileMeta | null>(null);
  const [sharing, setSharing] = useState<FileMeta | null>(null);

  const load = useCallback(async () => {
    try {
      setFiles(await api.listFiles(cls.id));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [cls.id]);

  /* Poll while any file is mid-edit so the status line tracks the laptop. */
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      void load();
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [load]);

  const upload = async (list: FileList | null) => {
    if (!list || list.length === 0) return;
    setBusy(true);
    setError(null);
    try {
      for (const file of Array.from(list)) {
        await api.uploadFile(cls.id, file);
      }
      await load();
    } catch (err) {
      setError(
        "Upload failed: " + (err instanceof Error ? err.message : String(err))
      );
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.value = "";
    }
  };

  const requestEdit = async (f: FileMeta) => {
    setError(null);
    try {
      await api.requestFileEdit(f.id);
      await load();
    } catch (err) {
      setError(
        "Could not start editing: " +
          (err instanceof Error ? err.message : String(err))
      );
    }
  };

  if (editing) {
    return (
      <OfficeEditor
        file={editing}
        onBack={() => {
          setEditing(null);
          void load();   /* the save callback may have bumped the version */
        }}
      />
    );
  }

  return (
    <div className="files-view">
      <header className="files-head">
        <button className="btn ghost" onClick={onBack}>
          Back
        </button>
        <h2>
          <span className="class-dot" style={{ background: cls.color }} />
          {cls.name} files
        </h2>
        <button
          className="btn primary"
          onClick={() => inputRef.current?.click()}
          disabled={busy}
        >
          {busy ? "Uploading..." : "Upload"}
        </button>
        <input
          ref={inputRef}
          type="file"
          multiple
          hidden
          accept=".docx,.xlsx,.pptx,.doc,.xls,.ppt,.odt,.ods,.odp,.txt,.csv,.rtf,.pdf,.md"
          onChange={(e) => void upload(e.target.files)}
        />
      </header>

      {error && <p className="error-line">{error}</p>}

      {files === null && <p className="dim">Loading files...</p>}
      {files !== null && files.length === 0 && (
        <p className="dim">
          No files yet. Upload a Word, Excel or PowerPoint document and you can
          edit it on your laptop from here.
        </p>
      )}

      <div className="file-list">
        {(files ?? []).map((f) => {
          const status = editLabel(f);
          const onLaptop =
            f.edit?.status === "requested" || f.edit?.status === "opened";
          return (
            <div className="file-row" key={f.id}>
              <div className="file-info">
                <span className="file-name">{f.name}</span>
                <span className="file-meta">
                  v{f.version} - {prettySize(f.size)}
                  {status ? ` - ${status}` : ""}
                </span>
              </div>
              <div className="file-actions">
                {f.hasPreview && (
                  <a
                    className="btn small ghost"
                    href={api.filePreviewUrl(f.id)}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Preview
                  </a>
                )}
                <a className="btn small ghost" href={api.fileUrl(f.id)} download={f.name}>
                  Download
                </a>
                <button
                  className="btn small ghost"
                  onClick={() => setSharing(f)}
                  title="Create a link so someone else can read or edit this"
                >
                  Share
                </button>
                {OFFICE_EXTS.has(f.ext) && (
                  <button
                    className="btn small primary"
                    onClick={() => setEditing(f)}
                    title="Edit here in DAWG OFFICE; every save becomes a new version"
                  >
                    Edit
                  </button>
                )}
                <button
                  className="btn small"
                  onClick={() => void requestEdit(f)}
                  disabled={onLaptop}
                  title="Opens this file in ONLYOFFICE on your laptop; every save comes back here as a new version"
                >
                  {onLaptop ? "Open on laptop" : "Edit on desktop"}
                </button>
              </div>
            </div>
          );
        })}
      </div>

      {sharing && (
        <ShareDialog file={sharing} onClose={() => setSharing(null)} />
      )}
    </div>
  );
}
