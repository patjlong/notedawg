/*
 * PupPanel (v1.12): PUP, the Parallel Understanding Partner.
 *
 * PUP listens to the lecture and offers the occasional useful thing. This is
 * the surface for that, and almost every decision here is about restraint:
 *
 *  - Collapsed by default. A button, not a panel. Nothing appears over the
 *    slides unless Pat opens it.
 *  - A count, not a stream. The badge says how many are waiting; it does not
 *    push them into view mid-sentence.
 *  - Every proposal shows its BASIS, the quote from the lecture that prompted
 *    it. Pat checks PUP rather than trusting it, and a proposal that cannot
 *    quote itself is an opinion.
 *  - Dismiss is as easy as keep. An assistant you cannot wave away gets muted.
 *
 * PUP writes nothing on its own. Keeping a proposal marks it kept; sending it
 * into the shared document is deliberately NOT wired yet, because the office
 * liveness work showed an append during Document Server's save window is
 * silently destroyed. Read-only until that is proven in the wild.
 */
import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { PupProposal, PupState } from "../types";

interface Props {
  noteId: string;
  classId: string;
  /** Controlled from the header now: PUP no longer floats over the page,
      where it competed with the toolbar and the Feedback button. */
  open: boolean;
  onClose(): void;
  onCount?(n: number): void;
  onAllowed?(allowed: boolean): void;
}

const KIND_LABEL: Record<string, string> = {
  definition: "Definition",
  answer: "Answer",
  connection: "Connects to",
  deadline: "Deadline",
  correction: "Check that",
};

export function PupPanel({
  noteId,
  classId,
  open,
  onClose,
  onCount,
  onAllowed,
}: Props) {
  const [state, setState] = useState<PupState | null>(null);
  const [items, setItems] = useState<PupProposal[]>([]);

  useEffect(() => {
    let stale = false;
    api
      .pupState(classId)
      .then((s) => {
        if (stale) return;
        setState(s);
        onAllowed?.(s.allowed);
      })
      .catch(() => !stale && setState(null));
    return () => {
      stale = true;
    };
  }, [classId]);

  const refresh = useCallback(() => {
    api
      .pupProposals(noteId, "new")
      .then((list) => {
        setItems(list);
        onCount?.(list.length);
      })
      .catch(() => {
        /* PUP being unreachable must never interrupt note taking */
      });
  }, [noteId]);

  useEffect(() => {
    if (!state?.allowed) return;
    refresh();
    /* 20s: fast enough to feel present in a lecture, slow enough that it is
       not another poller hammering the server. */
    const id = window.setInterval(refresh, 20000);
    return () => window.clearInterval(id);
  }, [state?.allowed, refresh]);

  const act = (id: string, status: "kept" | "dismissed") => {
    setItems((cur) => {
      const next = cur.filter((i) => i.id !== id);
      onCount?.(next.length);
      return next;
    });
    void api.pupSetStatus(id, status).catch(refresh);
  };

  /* No floating trigger any more: the header button IS PUP. Nothing here
     overlays the page, so nothing can cover the toolbar or the pages. */
  if (!state?.allowed || !open) return null;

  return (
    <>
      {open && (
        <section className="pup-panel" aria-label="PUP">
          <header className="pup-head">
            <strong>PUP</strong>
            <span className="dim pup-sub">listening, not writing</span>
            <button className="btn ghost small" onClick={onClose}>
              Hide
            </button>
          </header>

          {items.length === 0 && (
            <p className="dim pup-empty">
              Nothing worth interrupting you for yet. Most of a lecture should
              look like this.
            </p>
          )}

          <ul className="pup-list">
            {items.map((p) => (
              <li key={p.id} className={"pup-item conf-" + (p.confidence ?? "medium")}>
                <div className="pup-kind">
                  {KIND_LABEL[p.kind] ?? p.kind}
                  {p.t && <span className="dim pup-t">{p.t}</span>}
                  {p.confidence === "low" && (
                    <span className="dim pup-low">not sure</span>
                  )}
                </div>
                <p className="pup-text">{p.text}</p>
                {p.basis && (
                  <p className="pup-basis dim" title="What PUP heard that prompted this">
                    heard: &ldquo;{p.basis}&rdquo;
                  </p>
                )}
                <div className="pup-actions">
                  <button
                    className="btn ghost small"
                    onClick={() => act(p.id, "dismissed")}
                  >
                    Dismiss
                  </button>
                  <button
                    className="btn small"
                    onClick={() => act(p.id, "kept")}
                    title="Keep this. Sending it into the shared document comes later."
                  >
                    Keep
                  </button>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}
