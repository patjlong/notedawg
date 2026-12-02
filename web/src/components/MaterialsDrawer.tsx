/*
 * MaterialsDrawer (v1.10): the drill-down on the left.
 *
 * Everything tied to the class this note belongs to, in one list: lecture
 * slides, documents, the Canvas items, and Pat's other notes for the course.
 * The server groups them so the labels do not have to be re-derived here.
 *
 * Canvas rows are real deep links, so "what was this assignment again" is one
 * click from the lecture instead of a trip to the browser.
 */
import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { MaterialGroup } from "../types";

interface Props {
  noteId: string;
  /** Open a deck as the page background for the current page. */
  onPickDeck?: (docId: string, name: string) => void;
  onClose: () => void;
}

export function MaterialsDrawer({ noteId, onPickDeck, onClose }: Props) {
  const [groups, setGroups] = useState<MaterialGroup[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let stale = false;
    api
      .noteMaterials(noteId)
      .then((res) => {
        if (!stale) setGroups(res.groups);
      })
      .catch((err: unknown) => {
        if (!stale) setError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      stale = true;
    };
  }, [noteId]);

  return (
    <aside className="materials" aria-label="Supporting materials">
      <header className="materials-head">
        <strong>Materials</strong>
        <button className="btn ghost small" onClick={onClose} aria-label="Close materials">
          Close
        </button>
      </header>

      {error && <p className="error-line">{error}</p>}
      {!groups && !error && <p className="dim">Loading...</p>}

      {groups?.map((g) => (
        <div key={g.key} className="materials-group">
          <h4 className="materials-label">{g.label}</h4>
          {g.items.length === 0 && <p className="dim materials-empty">Nothing yet</p>}
          <ul className="materials-list">
            {g.items.map((item) => {
              if (item.kind === "canvas") {
                return (
                  <li key={item.id}>
                    <a
                      className="materials-row"
                      href={item.url ?? undefined}
                      target="_blank"
                      rel="noreferrer"
                    >
                      <span className="materials-name">{item.name}</span>
                      <span className="dim materials-meta">
                        {item.done ? "done" : item.date ?? ""}
                      </span>
                    </a>
                  </li>
                );
              }
              if (item.kind === "deck" && onPickDeck) {
                return (
                  <li key={item.id}>
                    <button
                      className="materials-row"
                      onClick={() => onPickDeck(item.id, item.name ?? "")}
                      title="Use as the background for this page"
                    >
                      <span className="materials-name">{item.name}</span>
                      <span className="dim materials-meta">slides</span>
                    </button>
                  </li>
                );
              }
              return (
                <li key={item.id}>
                  <span className="materials-row static">
                    <span className="materials-name">{item.name}</span>
                    <span className="dim materials-meta">
                      {item.kind === "file" ? item.ext ?? "" : "note"}
                    </span>
                  </span>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </aside>
  );
}
