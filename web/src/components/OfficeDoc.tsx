/*
 * OfficeDoc (v1.10): the DAWG OFFICE editor with no chrome around it.
 *
 * Extracted out of OfficeEditor so the same editor can run embedded in the
 * split-pane scratchpad as well as full screen from Files. Two changes matter
 * for embedding:
 *
 *  1. The mount id is unique per instance. OfficeEditor used a fixed
 *     "dawg-office-mount", which is fine for one full-screen editor and breaks
 *     the moment a second one exists on the page (both Document Server
 *     instances would target the same node).
 *  2. No header, no back button. The container decides the chrome.
 *
 * Saves still land as new versions through the same signed callback, so the
 * scratchpad shares one version history with the desktop editing path.
 */
import { useEffect, useId, useRef, useState } from "react";
import { api } from "../api/client";
import type { FileMeta } from "../types";

declare global {
  interface Window {
    DocsAPI?: {
      DocEditor: new (id: string, config: unknown) => { destroyEditor?: () => void };
    };
  }
}

function loadApiScript(dsUrl: string): Promise<void> {
  const src = `${dsUrl.replace(/\/$/, "")}/web-apps/apps/api/documents/api.js`;
  if (window.DocsAPI) return Promise.resolve();
  const existing = document.querySelector<HTMLScriptElement>(
    `script[data-dawg-office="1"]`
  );
  if (existing) {
    return new Promise((resolve, reject) => {
      existing.addEventListener("load", () => resolve());
      existing.addEventListener("error", () =>
        reject(new Error("could not load the DAWG OFFICE editor"))
      );
    });
  }
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.async = true;
    s.dataset.dawgOffice = "1";
    s.onload = () => resolve();
    s.onerror = () =>
      reject(new Error("could not reach DAWG OFFICE (is the mini up?)"));
    document.head.appendChild(s);
  });
}

/* Diagnostic breadcrumb.
 *
 * The editor lives in a cross-origin iframe, so when it stalls the host page
 * can see nothing: no console, no errors, just a skeleton. These beacons put
 * the sequence into the server log, which is the only place both halves of the
 * problem are visible at once. Cheap, fire-and-forget, no payload beyond a tag.
 */
function probe(tag: string): void {
  try {
    const slug = tag.replace(/[^A-Za-z0-9]+/g, "-").slice(0, 60);
    new Image().src = `/__probe__/office-${slug}/${Date.now()}`;
  } catch {
    /* never let diagnostics break the thing they are diagnosing */
  }
}

interface Props {
  file: FileMeta;
  /** Rendered above the editor surface when something goes wrong. */
  onError?: (message: string) => void;
}

export function OfficeDoc({ file, onError }: Props) {
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [stage, setStage] = useState<string | null>("loading the editor");
  const editorRef = useRef<{ destroyEditor?: () => void } | null>(null);
  /* useId gives a stable unique id per component instance, which is exactly
     what a second concurrent editor needs. It contains colons, which are legal
     in an id attribute but not in a CSS selector, so never query it by id. */
  const mountId = `dawg-office-${useId().replace(/[:]/g, "")}`;

  useEffect(() => {
    let disposed = false;
    setLoading(true);
    setError(null);
    (async () => {
      try {
        probe("start");
        const { config, dsUrl } = await api.officeSession(file.id);
        probe("session-ok");
        if (disposed) return;
        await loadApiScript(dsUrl);
        probe("apijs-loaded");
        if (disposed) return;
        if (!window.DocsAPI) throw new Error("editor API did not load");
        /* Wire Document Server's own event channel.
         *
         * Without this the editor fails MUTE: it renders its loading skeleton
         * and sits there, which is indistinguishable from "still loading" and
         * cost most of an afternoon of guessing on 2026-09-01. DS knows exactly
         * what went wrong and will say so if asked, so ask. */
        const withEvents = {
          ...(config as Record<string, unknown>),
          events: {
            onAppReady: () => {
              probe("onAppReady");
              if (!disposed) setStage("editor loaded, opening the document");
            },
            onDocumentReady: () => {
              probe("onDocumentReady");
              if (!disposed) {
                setStage(null);
                setLoading(false);
              }
            },
            onError: (e: { data?: { errorCode?: number; errorDescription?: string } }) => {
              const d = e?.data ?? {};
              probe("onError-" + String(d.errorCode ?? "x"));
              if (disposed) return;
              const message =
                "DAWG OFFICE error " +
                String(d.errorCode ?? "?") +
                (d.errorDescription ? ": " + d.errorDescription : "");
              setError(message);
              onError?.(message);
              setLoading(false);
            },
            onWarning: (e: { data?: { warningCode?: number; warningDescription?: string } }) => {
              const d = e?.data ?? {};
              // eslint-disable-next-line no-console
              console.warn("[dawg-office] warning", d.warningCode, d.warningDescription);
            },
          },
        };
        editorRef.current = new window.DocsAPI.DocEditor(mountId, withEvents);
        probe("editor-constructed");
        setStage("connecting to DAWG OFFICE");
        /* Failing to arrive is itself a result. If the document is not ready
           within 25s, say so instead of showing a skeleton indefinitely. */
        window.setTimeout(() => {
          if (!disposed) {
            setStage((cur) =>
              cur === null
                ? null
                : cur + " - taking longer than expected, the editor may be stuck"
            );
          }
        }, 25000);
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        probe("threw-" + message.slice(0, 40));
        if (disposed) return;
        setError(message);
        onError?.(message);
        setLoading(false);
      }
    })();
    return () => {
      probe("unmounted");
      disposed = true;
      /* Tearing the editor down flushes its pending save through the callback,
         so switching tabs or closing the note does not lose the last edits. */
      try {
        editorRef.current?.destroyEditor?.();
      } catch {
        /* already gone */
      }
      editorRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [file.id]);

  return (
    <div className="office-doc">
      {error && <p className="error-line">{error}</p>}
      {loading && !error && (
        <p className="dim office-loading">{stage ?? "Opening in DAWG OFFICE..."}</p>
      )}
      <div id={mountId} className="office-mount" />
    </div>
  );
}
