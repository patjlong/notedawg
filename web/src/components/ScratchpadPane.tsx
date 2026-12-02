/*
 * ScratchpadPane (v1.10): the right half of the split, replacing Word.
 *
 * Two tabs, and the separation between them is the point, not a preference:
 *
 *   Mine    - Pat types. PUP is never given write access to this document.
 *   Shared  - Pat and PUP both write, like two people in one file.
 *
 * That split is what keeps authorship unambiguous when coursework has to be
 * their own, provides an evidence trail for AI-assisted edits, and enforces
 * class-level AI restrictions
 * mid-lecture. See the PUP spec in the vault.
 *
 * Both are ordinary NoteDawg files, so versions, sharing and the desktop
 * editing path all work on them unchanged. The server creates them on first
 * request and returns the same document forever after.
 */
import { useEffect, useState } from "react";
import { api } from "../api/client";
import { OfficeDoc } from "./OfficeDoc";
import type { FileMeta } from "../types";

type Kind = "mine" | "shared";

interface Props {
  noteId: string;
  /** Full width, slides hidden. Word's ribbon needs room. */
  full: boolean;
  onToggleFull: () => void;
}

export function ScratchpadPane({ noteId, full, onToggleFull }: Props) {
  const [kind, setKind] = useState<Kind>("mine");
  /* Cache per kind so flipping tabs does not re-request, and so an editor that
     is torn down and remounted keeps pointing at the same document. */
  const [pads, setPads] = useState<Partial<Record<Kind, FileMeta>>>({});
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    setPads({});
    setError(null);
  }, [noteId]);

  useEffect(() => {
    if (pads[kind]) return;
    let stale = false;
    setLoading(true);
    api
      .noteScratchpad(noteId, kind)
      .then((meta) => {
        if (stale) return;
        setPads((prev) => ({ ...prev, [kind]: meta }));
        setError(null);
      })
      .catch((err: unknown) => {
        if (stale) return;
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!stale) setLoading(false);
      });
    return () => {
      stale = true;
    };
  }, [noteId, kind, pads]);

  const pad = pads[kind];

  return (
    <section className="scratchpad" aria-label="Scratchpad">
      <div className="scratchpad-tabs" role="tablist">
        <button
          role="tab"
          aria-selected={kind === "mine"}
          className={"pad-tab" + (kind === "mine" ? " active" : "")}
          onClick={() => setKind("mine")}
        >
          Mine
        </button>
        <button
          role="tab"
          aria-selected={kind === "shared"}
          className={"pad-tab" + (kind === "shared" ? " active" : "")}
          onClick={() => setKind("shared")}
          title="PUP can write here. Your own scratchpad stays private."
        >
          Shared with PUP
        </button>
        {kind === "mine" && (
          <span className="pad-note dim">PUP cannot write here</span>
        )}
        <button
          className="btn ghost small pad-expand"
          onClick={onToggleFull}
          title={
            full
              ? "Back to the split view with the slides"
              : "Give the document the full window. The ribbon needs the width."
          }
        >
          {full ? "Split" : "Expand"}
        </button>
      </div>

      {error && <p className="error-line">{error}</p>}
      {loading && !pad && !error && (
        <p className="dim office-loading">Opening your scratchpad...</p>
      )}
      {/* Keyed on the file so switching tabs tears the old editor down
          properly, which is also what flushes its last save. */}
      {pad && <OfficeDoc key={pad.id} file={pad} />}
    </section>
  );
}
