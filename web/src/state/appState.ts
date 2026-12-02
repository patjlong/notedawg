/*
 * Zustand app store (frozen contract, docs/MODULE-CONTRACT.md).
 * updatePage applies locally (store + IndexedDB) immediately and enqueues the
 * PUT debounced 800ms per page.
 */
import { create } from "zustand";
import type { StoreApi, UseBoundStore } from "zustand";
import type { AgendaItem, ClassInfo, Note, Page, PageBackground, ScheduleNow } from "../types";
import { api } from "../api/client";
import { db } from "../store/db";
import { enqueue, registerServerPageHandler } from "../store/sync";

export interface AppState {
  classes: ClassInfo[];
  currentClassId: string | null;
  currentNote: Note | null;
  pages: Record<string, Page>;
  tool: "pen" | "highlighter" | "eraser" | "text" | "pan" | "select";
  penColor: string;
  penSize: number;
  recElapsed: number | null;
  syncState: { queued: number; online: boolean };

  /* v1.1: top-level view routing + schedule/agenda data
     v1.4: adds the "live" view (LiveNotesView overlay) */
  view: "library" | "calendar" | "live";
  scheduleNow: ScheduleNow | null;
  agenda: AgendaItem[];
  agendaLoaded: boolean;

  /* v1.4: which live session LiveNotesView shows. App renders the view as a
     full-screen overlay while view === "live", so an open NoteEditor (and
     its running recorder) stays mounted underneath; closing the view simply
     reveals where the user came from (editor if recording here, else
     library). startedAt drives the elapsed clock. */
  liveTarget: { liveId: string; classId: string; startedAt: number } | null;

  loadClasses(): Promise<void>;
  openClass(classId: string): Promise<void>;
  closeClass(): void;
  openNote(noteId: string): Promise<void>;
  closeNote(): void;
  newNote(title: string): Promise<void>;
  updatePage(page: Page): void;
  addPage(afterIndex: number, background?: PageBackground): Promise<void>;
  setTool(tool: AppState["tool"]): void;
  setPenColor(color: string): void;
  setPenSize(size: number): void;
  setRec(elapsed: number | null): void;
  applyServer(page: Page): void;

  setView(view: AppState["view"]): void;
  openLiveView(liveId: string, classId: string, startedAt: number): void;
  closeLiveView(): void;
  loadScheduleNow(): Promise<void>;
  loadAgenda(from: string, to: string): Promise<void>;
  setAgendaDone(id: string, done: boolean): Promise<void>;
}

const SAVE_DEBOUNCE_MS = 800;
const saveTimers = new Map<string, number>();

/* Agenda offline cache. IndexedDB is at version 1 (frozen) so a new object
   store would need a version bump; localStorage carries the payload instead. */
const AGENDA_CACHE_KEY = "nd_agenda_cache";

function readAgendaCache(): AgendaItem[] | null {
  try {
    const raw = localStorage.getItem(AGENDA_CACHE_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    const items = (parsed as { items?: unknown }).items;
    return Array.isArray(items) ? (items as AgendaItem[]) : null;
  } catch {
    return null;
  }
}

function writeAgendaCache(items: AgendaItem[]): void {
  try {
    localStorage.setItem(AGENDA_CACHE_KEY, JSON.stringify({ items, cachedAt: Date.now() }));
  } catch {
    /* storage full or unavailable; the agenda still works online */
  }
}

function schedulePut(pageId: string): void {
  const prev = saveTimers.get(pageId);
  if (prev !== undefined) window.clearTimeout(prev);
  saveTimers.set(
    pageId,
    window.setTimeout(() => {
      saveTimers.delete(pageId);
      const latest = useApp.getState().pages[pageId];
      if (!latest) return;
      void enqueue({ method: "PUT", path: `/api/pages/${pageId}`, body: latest });
    }, SAVE_DEBOUNCE_MS)
  );
}

export const useApp: UseBoundStore<StoreApi<AppState>> = create<AppState>()(
  (set, get) => ({
    classes: [],
    currentClassId: null,
    currentNote: null,
    pages: {},
    tool: "pen",
    penColor: "#1a1f26",
    penSize: 2,
    recElapsed: null,
    syncState: { queued: 0, online: navigator.onLine },
    view: "library",
    scheduleNow: null,
    agenda: [],
    agendaLoaded: false,
    liveTarget: null,

    async loadClasses() {
      const d = await db;
      try {
        const classes = await api.getClasses();
        classes.sort((a, b) => a.order - b.order);
        set({ classes });
        for (const c of classes) await d.put("classes", c);
      } catch {
        const cached = (await d.getAll("classes")) as ClassInfo[];
        cached.sort((a, b) => a.order - b.order);
        set({ classes: cached });
      }
    },

    async openClass(classId) {
      set({ currentClassId: classId });
    },

    closeClass() {
      set({ currentClassId: null });
    },

    async openNote(noteId) {
      const d = await db;
      let note: Note;
      try {
        note = await api.getNote(noteId);
        await d.put("notes", note);
      } catch (err) {
        const cached = (await d.get("notes", noteId)) as Note | undefined;
        if (!cached) throw err;
        note = cached;
      }

      /* Pages with a queued (unflushed) PUT keep their local copy so offline
         edits are not clobbered by a stale server read. */
      const queuedPaths = new Set(
        ((await d.getAll("mutationQueue")) as { path: string }[]).map((m) => m.path)
      );

      const pages: Record<string, Page> = {};
      for (const pageId of note.pageIds) {
        let page: Page | undefined;
        if (queuedPaths.has(`/api/pages/${pageId}`)) {
          page = (await d.get("pages", pageId)) as Page | undefined;
        }
        if (!page) {
          try {
            page = await api.getPage(pageId);
            await d.put("pages", page);
          } catch {
            page = (await d.get("pages", pageId)) as Page | undefined;
          }
        }
        if (page) pages[pageId] = page;
      }

      set({ currentNote: note, pages, currentClassId: note.classId });
    },

    closeNote() {
      set({ currentNote: null, pages: {}, recElapsed: null });
    },

    async newNote(title) {
      const classId = get().currentClassId;
      if (!classId) return;
      const note = await api.createNote(classId, title);
      const d = await db;
      await d.put("notes", note);
      await get().openNote(note.id);
    },

    updatePage(page) {
      const next: Page = { ...page, updatedAt: Date.now() };
      set((s) => ({ pages: { ...s.pages, [next.id]: next } }));
      void db.then((d) => d.put("pages", next));
      schedulePut(next.id);
    },

    /* Requires connectivity: the server assigns page ids and splices the
       note's pageIds. Callers surface the failure as a toast. */
    async addPage(afterIndex, background) {
      const note = get().currentNote;
      if (!note) return;
      const page = await api.createPage(note.id, afterIndex, background);
      const pageIds = [...note.pageIds];
      pageIds.splice(afterIndex + 1, 0, page.id);
      const nextNote: Note = { ...note, pageIds, updatedAt: Date.now() };
      set((s) => ({
        currentNote: nextNote,
        pages: { ...s.pages, [page.id]: page },
      }));
      const d = await db;
      await d.put("pages", page);
      await d.put("notes", nextNote);
    },

    setTool(tool) {
      set({ tool });
    },

    setPenColor(color) {
      set({ penColor: color });
    },

    setPenSize(size) {
      set({ penSize: size });
    },

    setRec(elapsed) {
      set({ recElapsed: elapsed });
    },

    setView(view) {
      set({ view });
    },

    openLiveView(liveId, classId, startedAt) {
      set({ liveTarget: { liveId, classId, startedAt }, view: "live" });
    },

    /* Back to "library" always works: with a note open the editor takes
       precedence in App, so the user lands wherever they came from. */
    closeLiveView() {
      set({ view: "library", liveTarget: null });
    },

    /* Best-effort: the banner and title prefill are conveniences, so any
       failure (offline, old server without v1.1) is swallowed silently. */
    async loadScheduleNow() {
      try {
        const scheduleNow = await api.getScheduleNow();
        set({ scheduleNow });
      } catch {
        /* keep whatever we last knew */
      }
    },

    /* Hydrates from the localStorage cache first (instant when offline),
       then replaces the fetched window's items on a successful refresh. */
    async loadAgenda(from, to) {
      if (!get().agendaLoaded) {
        const cached = readAgendaCache();
        set({ agenda: cached ?? [], agendaLoaded: true });
      }
      try {
        const items = await api.getAgenda(from, to);
        set((s) => {
          const kept = s.agenda.filter((it) => it.date < from || it.date > to);
          const agenda = [...kept, ...items];
          writeAgendaCache(agenda);
          return { agenda };
        });
      } catch {
        /* offline: the cached items stay on screen */
      }
    },

    /* Optimistic: flip locally, POST, revert on failure. */
    async setAgendaDone(id, done) {
      const flip = (items: AgendaItem[], value: boolean) =>
        items.map((it) => (it.id === id ? { ...it, done: value } : it));
      set((s) => {
        const agenda = flip(s.agenda, done);
        writeAgendaCache(agenda);
        return { agenda };
      });
      try {
        const updated = await api.setAgendaDone(id, done);
        set((s) => {
          const agenda = s.agenda.map((it) => (it.id === id ? updated : it));
          writeAgendaCache(agenda);
          return { agenda };
        });
      } catch {
        set((s) => {
          const agenda = flip(s.agenda, !done);
          writeAgendaCache(agenda);
          return { agenda };
        });
      }
    },

    applyServer(page) {
      const cur = get().pages[page.id];
      if (cur && cur.rev >= page.rev) return;
      /* Only refresh bookkeeping fields if the page is currently loaded;
         a full overwrite could revert strokes drawn while the PUT was in
         flight (rev is server-owned, content is last-writer-wins local). */
      if (cur) {
        const merged: Page = { ...cur, rev: page.rev, updatedAt: page.updatedAt };
        set((s) => ({ pages: { ...s.pages, [page.id]: merged } }));
        void db.then((d) => d.put("pages", merged));
      } else {
        void db.then((d) => d.put("pages", page));
      }
    },
  })
);

registerServerPageHandler((page) => useApp.getState().applyServer(page));
