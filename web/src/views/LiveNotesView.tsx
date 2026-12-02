/*
 * LiveNotesView (v1.4, docs/API-CONTRACT.md "live lecture notes"): while a
 * live session runs, undergrad-style notes grow in near-real-time. App
 * renders this as a full-screen overlay above whatever the user was in, so
 * an open NoteEditor keeps recording underneath and Back simply reveals
 * where the user came from (editor if recording here, else library).
 * - polls GET /api/live/<id>/state every 8s, paused while the tab is hidden
 *   (an immediate refresh fires on return)
 * - notes render newest-last with kind chips; deadline/date/event in rust
 * - dimmed "latest transcript" tail block under the notes
 * - auto-scrolls to the newest note unless the user scrolled up; a
 *   "Jump to latest" pill resumes following
 */
import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { useApp } from "../state/appState";
import type { LiveNoteKind, LiveState } from "../types";

const POLL_MS = 8_000;
/* within this many px of the bottom still counts as "following along" */
const PIN_SLOP_PX = 48;

const KIND_LABEL: Record<LiveNoteKind, string> = {
  topic: "Topic",
  definition: "Definition",
  keyword: "Keyword",
  deadline: "Deadline",
  date: "Date",
  event: "Event",
  note: "Note",
};

function mmss(sec: number): string {
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${s.toString().padStart(2, "0")}`;
}

export function LiveNotesView() {
  const target = useApp((s) => s.liveTarget);
  const classes = useApp((s) => s.classes);
  const closeLiveView = useApp((s) => s.closeLiveView);

  const [live, setLive] = useState<LiveState | null>(null);
  const [stale, setStale] = useState(false);
  const [elapsed, setElapsed] = useState(() =>
    target ? Math.max(0, Math.floor((Date.now() - target.startedAt) / 1000)) : 0
  );
  const [pinned, setPinned] = useState(true);
  const scrollRef = useRef<HTMLDivElement>(null);
  const pinnedRef = useRef(true);

  const liveId = target?.liveId ?? null;
  const startedAt = target?.startedAt ?? 0;
  const status: LiveState["status"] = live?.status ?? "live";

  /* Poll every 8s; skip fetches while hidden and refresh immediately on
     return. Polling stops for good once the session reports "stopped". */
  useEffect(() => {
    if (!liveId) return;
    let disposed = false;
    let ended = false;
    const poll = async () => {
      if (disposed || ended || document.hidden) return;
      try {
        const s = await api.liveState(liveId);
        if (disposed) return;
        setLive(s);
        setStale(false);
        if (s.status === "stopped") ended = true;
      } catch {
        if (!disposed) setStale(true);
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), POLL_MS);
    const onVisible = () => {
      if (!document.hidden) void poll();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [liveId]);

  /* Elapsed ticker; freezes once the session ends. */
  useEffect(() => {
    if (!liveId || status === "stopped") return;
    const timer = window.setInterval(() => {
      setElapsed(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    }, 1_000);
    return () => window.clearInterval(timer);
  }, [liveId, startedAt, status]);

  /* Follow the feed while pinned; a fresh poll re-pins to the bottom. */
  useEffect(() => {
    const el = scrollRef.current;
    if (el && pinnedRef.current) el.scrollTop = el.scrollHeight;
  }, [live]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < PIN_SLOP_PX;
    pinnedRef.current = atBottom;
    setPinned(atBottom);
  };

  const jumpToLatest = () => {
    const el = scrollRef.current;
    if (!el) return;
    pinnedRef.current = true;
    setPinned(true);
    el.scrollTop = el.scrollHeight;
  };

  if (!target) return null;

  const cls = classes.find((c) => c.id === target.classId) ?? null;
  const notes = live && Array.isArray(live.notes) ? live.notes : [];
  const tail = live && Array.isArray(live.transcriptTail) ? live.transcriptTail : [];

  return (
    <div className="live-view">
      <header className="live-head">
        <button className="btn ghost" onClick={closeLiveView}>
          Back
        </button>
        <h2 className="live-title">
          <span className="class-dot" style={{ background: cls?.color ?? "#d8a05c" }} />
          <span className="live-class-name">{cls?.name ?? target.classId}</span>
        </h2>
        <span className={"live-status-pill" + (status === "stopped" ? " ended" : "")}>
          {status === "stopped" ? (
            "Ended"
          ) : (
            <>
              <span className="live-dot" />
              Live
            </>
          )}
        </span>
        <span className="live-elapsed">{mmss(elapsed)}</span>
      </header>

      {stale && <p className="live-warn">Connection lost - retrying...</p>}

      <div className="live-body">
        <div className="live-scroll" ref={scrollRef} onScroll={handleScroll}>
          <div className="live-feed">
            {notes.length === 0 && (
              <p className="live-empty">Listening... notes appear as topics come up.</p>
            )}
            {notes.map((n, i) => {
              const known = n.kind in KIND_LABEL;
              return (
                <div key={i} className="live-note-row">
                  <span className="live-note-time">{n.t}</span>
                  <span className={"kind-chip lk-" + (known ? n.kind : "note")}>
                    {known ? KIND_LABEL[n.kind] : n.kind}
                  </span>
                  <span className="live-note-text">{n.text}</span>
                </div>
              );
            })}
            {tail.length > 0 && (
              <div className="live-tail">
                <div className="live-tail-label">Latest transcript</div>
                {tail.join("\n")}
              </div>
            )}
          </div>
        </div>
        {!pinned && (
          <button className="jump-latest" onClick={jumpToLatest}>
            Jump to latest
          </button>
        )}
      </div>
    </div>
  );
}
