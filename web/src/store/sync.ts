/*
 * Offline sync layer (frozen contract, docs/MODULE-CONTRACT.md).
 * - enqueue: persist a mutation to the IndexedDB queue, then try to flush.
 * - startSyncLoop: flush on window "online", visibilitychange, 15s interval.
 * - Flush walks the queue in qid order; a network failure stops the pass
 *   (retry later); a 4xx drops the mutation with a console log; a 5xx stops
 *   the pass so the mutation is retried.
 * - pullClass: prefetch a class's notes, pages, doc metadata and PDF blobs
 *   into IndexedDB for offline use.
 */
import { db } from "./db";
import { api, apiFetch } from "../api/client";
import type { Page, QueuedMutation } from "../types";

export { apiFetch };

type SyncState = { queued: number; online: boolean };

let onStateCb: ((s: SyncState) => void) | null = null;
let lastState: SyncState = {
  queued: 0,
  online: typeof navigator !== "undefined" ? navigator.onLine : true,
};
let started = false;
let flushing = false;

/* appState registers a handler so flushed PUT /api/pages responses (with the
   server-bumped rev) can be applied without a circular import. */
let onServerPage: ((page: Page) => void) | null = null;
export function registerServerPageHandler(fn: (page: Page) => void): void {
  onServerPage = fn;
}

function emit(partial: Partial<SyncState>): void {
  lastState = { ...lastState, ...partial };
  onStateCb?.(lastState);
}

async function refreshQueuedCount(): Promise<void> {
  const d = await db;
  const n = await d.count("mutationQueue");
  emit({ queued: n });
}

export async function enqueue(
  m: Omit<QueuedMutation, "qid" | "queuedAt">
): Promise<void> {
  const d = await db;
  await d.add("mutationQueue", { ...m, queuedAt: Date.now() });
  await refreshQueuedCount();
  void flush();
}

async function flush(): Promise<void> {
  if (flushing) return;
  flushing = true;
  try {
    const d = await db;
    const entries = (await d.getAll("mutationQueue")) as QueuedMutation[];
    for (const m of entries) {
      let res: Response;
      try {
        res = await apiFetch(m.path, {
          method: m.method,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(m.body),
        });
      } catch {
        /* network failure: stop this pass, keep the queue intact */
        emit({ online: false });
        return;
      }
      emit({ online: true });
      if (res.ok) {
        if (m.method === "PUT" && m.path.startsWith("/api/pages/") && onServerPage) {
          try {
            onServerPage((await res.json()) as Page);
          } catch {
            /* response body was not a page; nothing to apply */
          }
        }
        await d.delete("mutationQueue", m.qid);
        continue;
      }
      if (res.status >= 400 && res.status < 500) {
        console.error(
          `[sync] dropping mutation ${m.method} ${m.path} (HTTP ${res.status})`,
          m.body
        );
        await d.delete("mutationQueue", m.qid);
        continue;
      }
      /* 5xx: stop the pass, retry the same mutation later */
      return;
    }
  } finally {
    flushing = false;
    void refreshQueuedCount();
  }
}

export function startSyncLoop(onState: (s: SyncState) => void): void {
  onStateCb = onState;
  onState(lastState);
  void refreshQueuedCount();
  if (started) return;
  started = true;
  window.addEventListener("online", () => {
    emit({ online: true });
    void flush();
  });
  window.addEventListener("offline", () => emit({ online: false }));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") void flush();
  });
  window.setInterval(() => void flush(), 15_000);
  void flush();
}

export async function pullClass(classId: string): Promise<void> {
  const d = await db;
  /* Never clobber a page that still has unsynced local edits queued. */
  const queuedPaths = new Set(
    ((await d.getAll("mutationQueue")) as QueuedMutation[]).map((m) => m.path)
  );

  const notes = await api.getClassNotes(classId);
  for (const note of notes) {
    await d.put("notes", note);
    for (const pageId of note.pageIds) {
      if (queuedPaths.has(`/api/pages/${pageId}`)) continue;
      const page = await api.getPage(pageId);
      await d.put("pages", page);
    }
  }

  const docs = await api.getDocs(classId);
  for (const doc of docs) {
    await d.put("docs", doc);
    const existing = (await d.get("docblobs", doc.id)) as ArrayBuffer | undefined;
    if (existing && existing.byteLength === doc.bytes) continue;
    const res = await apiFetch(`/api/docs/${doc.id}.pdf`);
    if (!res.ok) throw new Error(`doc ${doc.id} download failed (HTTP ${res.status})`);
    await d.put("docblobs", await res.arrayBuffer(), doc.id);
  }
}
