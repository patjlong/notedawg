/*
 * Library: class cards grid, then the selected class's notes list with a
 * "New note" flow. Notes come from the network when possible and from
 * IndexedDB when offline. v1.1: "Now" schedule banner + smart new-note
 * title prefill from GET /api/schedule/now, and a Calendar entry point.
 * v1.4: polls GET /api/live/active (mount + 30s) and shows a rust LIVE
 * pill above the class grid that opens LiveNotesView for the session.
 * v1.5: the New note form fetches GET /api/suggest/titles and offers up
 * to 5 tappable title chips under the input (silently none on failure).
 */
import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { db } from "../store/db";
import { useApp } from "../state/appState";
import { SettingsModal } from "../components/SettingsModal";
import { FilesView } from "./FilesView";
import { fmtTime } from "./CalendarView";
import type { LiveSessionMeta, Note, TitleSuggestion } from "../types";

const LIVE_POLL_MS = 30_000;

export function Library() {
  const classes = useApp((s) => s.classes);
  const currentClassId = useApp((s) => s.currentClassId);
  const openClass = useApp((s) => s.openClass);
  const closeClass = useApp((s) => s.closeClass);
  const openNote = useApp((s) => s.openNote);
  const newNote = useApp((s) => s.newNote);
  const setView = useApp((s) => s.setView);
  const openLiveView = useApp((s) => s.openLiveView);
  const scheduleNow = useApp((s) => s.scheduleNow);
  const loadScheduleNow = useApp((s) => s.loadScheduleNow);

  const [notes, setNotes] = useState<Note[] | null>(null);
  const [liveSessions, setLiveSessions] = useState<LiveSessionMeta[]>([]);
  const [showSettings, setShowSettings] = useState(false);
  const [showFiles, setShowFiles] = useState(false);
  const [creating, setCreating] = useState(false);
  const [title, setTitle] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [suggestions, setSuggestions] = useState<TitleSuggestion[]>([]);
  const titleInputRef = useRef<HTMLInputElement | null>(null);

  const cls = classes.find((c) => c.id === currentClassId) ?? null;

  /* v1.5: title suggestion chips - fetched each time the New note form
     opens (fresh "in class now" / "due Wed" ranking); silently no chips
     on failure or offline. Cleared when the form closes so stale chips
     never flash on the next open. */
  useEffect(() => {
    if (!creating || !currentClassId) {
      setSuggestions([]);
      return;
    }
    let stale = false;
    (async () => {
      try {
        const list = await api.getTitleSuggestions(currentClassId);
        if (!stale) setSuggestions(list);
      } catch {
        if (!stale) setSuggestions([]);
      }
    })();
    return () => {
      stale = true;
    };
  }, [creating, currentClassId]);

  /* Both the class grid and the class notes view refresh the schedule on
     mount / class change; failures are swallowed inside loadScheduleNow. */
  useEffect(() => {
    void loadScheduleNow();
  }, [loadScheduleNow, currentClassId]);

  /* v1.4: LIVE pill data - poll active sessions on mount + every 30s.
     Failures (offline, pre-v1.4 server) keep the last known list so a
     network blip does not flap the pill; a stopped session drops off on
     the next successful poll. */
  useEffect(() => {
    let disposed = false;
    const poll = async () => {
      try {
        const sessions = await api.liveActive();
        if (!disposed) setLiveSessions(sessions.filter((s) => s.status === "live"));
      } catch {
        /* silently keep whatever we last knew */
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), LIVE_POLL_MS);
    return () => {
      disposed = true;
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    if (!currentClassId) {
      setNotes(null);
      return;
    }
    let stale = false;
    setNotes(null);
    (async () => {
      try {
        const list = await api.getClassNotes(currentClassId);
        const d = await db;
        for (const n of list) await d.put("notes", n);
        if (!stale) setNotes(list);
      } catch {
        const d = await db;
        const cached = ((await d.getAll("notes")) as Note[])
          .filter((n) => n.classId === currentClassId)
          .sort((a, b) => b.updatedAt - a.updatedAt);
        if (!stale) setNotes(cached);
      }
    })();
    return () => {
      stale = true;
    };
  }, [currentClassId]);

  const create = async () => {
    const t = title.trim();
    if (!t) return;
    setBusy(true);
    setError(null);
    try {
      await newNote(t);
      setCreating(false);
      setTitle("");
    } catch (err) {
      setError(
        "Could not create the note (are you online?): " +
          (err instanceof Error ? err.message : String(err))
      );
    } finally {
      setBusy(false);
    }
  };

  const open = async (noteId: string) => {
    setError(null);
    try {
      await openNote(noteId);
    } catch (err) {
      setError(
        "Could not open the note: " +
          (err instanceof Error ? err.message : String(err))
      );
    }
  };

  const nowClassId = scheduleNow?.classId ?? null;

  /* v1.5: at most 5 chips. When the scheduleNow auto-prefill title is also
     a suggestion, that chip renders first (and shows selected while the
     input still holds it); the server's ranking is otherwise preserved
     (Array.prototype.sort is stable). Titles are server-deduped. */
  const prefillTitle =
    cls && cls.id === nowClassId ? (scheduleNow?.suggestedTitle ?? null) : null;
  const chips = [...suggestions]
    .sort(
      (a, b) =>
        Number(b.title === prefillTitle) - Number(a.title === prefillTitle)
    )
    .slice(0, 5);
  const typedTitle = title.trim();
  const nowClass = nowClassId ? classes.find((c) => c.id === nowClassId) ?? null : null;
  const nowLabel =
    nowClassId && scheduleNow
      ? `Now: ${scheduleNow.className ?? nowClassId}` +
        (scheduleNow.until ? ` until ${fmtTime(scheduleNow.until)}` : "") +
        (scheduleNow.room ? ` - ${scheduleNow.room}` : "")
      : null;

  if (cls && showFiles) {
    return <FilesView cls={cls} onBack={() => setShowFiles(false)} />;
  }

  return (
    <div className="library">
      <header className="library-header">
        <img className="lockup header" src="/brand/notedawg-lockup.png" alt="NoteDawg" />
        <div className="library-actions">
          <button
            className="btn ghost"
            onClick={() => setView("calendar")}
            title="Calendar"
            aria-label="Calendar"
          >
            Calendar
          </button>
          <button
            className="btn ghost"
            onClick={() => setShowSettings(true)}
            title="Settings"
            aria-label="Settings"
          >
            Settings
          </button>
        </div>
      </header>

      {error && <p className="error-line">{error}</p>}

      {!cls && nowClassId && nowLabel && (
        <button
          className="now-banner"
          onClick={() => void openClass(nowClassId)}
          title="Open this class"
        >
          <span className="class-dot" style={{ background: nowClass?.color ?? "#7c5cff" }} />
          <span className="now-text">{nowLabel}</span>
        </button>
      )}

      {!cls &&
        liveSessions.map((s) => {
          const liveCls = classes.find((c) => c.id === s.classId) ?? null;
          return (
            /* Not a single button any more. A session can outlive the device
               that started it (a tab closed, a battery died), and until this
               had a Stop the only way to end one was from the server. One ran
               for 80 minutes on 2026-09-01 because there was nowhere to press. */
            <div key={s.liveId} className="live-pill">
              <button
                className="live-pill-main"
                onClick={() => openLiveView(s.liveId, s.classId, s.startedAt)}
                title="A lecture is being live-noted right now - tap to watch"
              >
                <span className="live-dot" />
                <span className="now-text">LIVE - {liveCls?.name ?? s.classId}</span>
              </button>
              <button
                className="live-stop"
                title="Stop this live session and PUP with it"
                onClick={async (e) => {
                  e.stopPropagation();
                  /* Confirm, because stopping the wrong one mid-lecture loses
                     the live notes for the rest of it. */
                  if (!window.confirm(
                    `Stop live notes for ${liveCls?.name ?? s.classId}? ` +
                    "PUP stops listening too. The recording itself is unaffected."
                  )) return;
                  try {
                    await api.liveStop(s.liveId);
                  } catch {
                    /* already stopped is fine; the poll below settles it */
                  }
                  const sessions = await api.liveActive().catch(() => []);
                  setLiveSessions(sessions.filter((x) => x.status === "live"));
                }}
              >
                Stop
              </button>
            </div>
          );
        })}

      {!cls && (
        <div className="class-grid">
          {classes.length === 0 && (
            <p className="dim">
              No classes yet. Check the server token in Settings, then reload.
            </p>
          )}
          {classes.map((c) => (
            <button
              key={c.id}
              className="class-card"
              style={{ borderTopColor: c.color }}
              onClick={() => void openClass(c.id)}
            >
              <span className="class-dot" style={{ background: c.color }} />
              <span className="class-name">{c.name}</span>
            </button>
          ))}
        </div>
      )}

      {cls && (
        <div className="notes-panel">
          <div className="notes-head">
            <button className="btn ghost" onClick={closeClass}>
              Back
            </button>
            <button
              className="btn ghost"
              onClick={() => setShowFiles(true)}
              title="Word, Excel and PowerPoint files for this class"
            >
              Files
            </button>
            <h2>
              <span className="class-dot" style={{ background: cls.color }} />
              {cls.name}
            </h2>
            <button
              className="btn primary"
              onClick={() => {
                /* Smart new note: while this class is live, prefill the
                   suggested title (still editable in the input). */
                if (!title && cls.id === nowClassId && scheduleNow?.suggestedTitle) {
                  setTitle(scheduleNow.suggestedTitle);
                }
                setCreating(true);
              }}
            >
              New note
            </button>
          </div>

          {cls.id === nowClassId && nowLabel && (
            <div className="now-banner static">
              <span className="class-dot" style={{ background: cls.color }} />
              <span className="now-text">{nowLabel}</span>
            </div>
          )}

          {creating && (
            <>
              <div className="new-note-row">
                <input
                  autoFocus
                  ref={titleInputRef}
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void create();
                    if (e.key === "Escape") setCreating(false);
                  }}
                  placeholder="Note title"
                />
                <button className="btn primary" disabled={busy} onClick={() => void create()}>
                  Create
                </button>
                <button className="btn ghost" onClick={() => setCreating(false)}>
                  Cancel
                </button>
              </div>
              {chips.length > 0 && (
                <div className="suggest-row">
                  {chips.map((s) => (
                    <button
                      key={s.title}
                      type="button"
                      className={
                        "suggest-chip" + (s.title === typedTitle ? " selected" : "")
                      }
                      aria-pressed={s.title === typedTitle}
                      onClick={() => {
                        /* Fill, don't create: the title stays editable and
                           Enter/Create still commits it. */
                        setTitle(s.title);
                        titleInputRef.current?.focus();
                      }}
                    >
                      <span className="suggest-title">{s.title}</span>
                      {s.reason && <span className="suggest-reason">{s.reason}</span>}
                    </button>
                  ))}
                </div>
              )}
            </>
          )}

          {notes === null && <p className="dim">Loading notes...</p>}
          {notes !== null && notes.length === 0 && (
            <p className="dim">No notes in this class yet.</p>
          )}
          {notes !== null &&
            notes.map((n) => (
              <button key={n.id} className="note-row" onClick={() => void open(n.id)}>
                <span className="note-title">{n.title}</span>
                <span className="note-date">
                  {new Date(n.updatedAt).toLocaleString()}
                </span>
              </button>
            ))}
        </div>
      )}

      {showSettings && <SettingsModal onClose={() => setShowSettings(false)} />}
    </div>
  );
}
