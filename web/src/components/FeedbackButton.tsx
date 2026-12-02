/*
 * FeedbackButton (v1.9): the crash-test loop.
 *
 * Two weeks of real classes only pay off if the annoyance gets captured in the
 * three seconds Pat has between slides. So: one always-visible button, four
 * kind chips, a text box, send. Context (view, class, note, version, online
 * state) is filled in automatically, because nobody stops mid-lecture to
 * describe where they were.
 *
 * Offline, the note is queued in localStorage and flushed on the next load.
 * The moments most worth capturing are exactly the ones where the network just
 * dropped, so losing them would defeat the point.
 */
import { useEffect, useState } from "react";
import { api } from "../api/client";
import { useApp } from "../state/appState";

type Kind = "bug" | "idea" | "question" | "praise";

const QUEUE_KEY = "nd_feedback_queue";
const KINDS: { id: Kind; label: string }[] = [
  { id: "bug", label: "Broken" },
  { id: "idea", label: "Idea" },
  { id: "question", label: "Question" },
  { id: "praise", label: "Good" },
];

interface Queued {
  kind: Kind;
  text: string;
  context: Record<string, unknown>;
}

function readQueue(): Queued[] {
  try {
    const raw = localStorage.getItem(QUEUE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function writeQueue(items: Queued[]): void {
  try {
    localStorage.setItem(QUEUE_KEY, JSON.stringify(items.slice(-20)));
  } catch {
    /* private mode or full: the send simply will not survive a reload */
  }
}

export function FeedbackButton({ inline = false }: { inline?: boolean } = {}) {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<Kind>("bug");
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const view = useApp((s) => s.view);
  const classId = useApp((s) => s.currentClassId);
  const note = useApp((s) => s.currentNote);

  /* Flush anything captured while offline, once, on mount. */
  useEffect(() => {
    const queued = readQueue();
    if (queued.length === 0) return;
    (async () => {
      const left: Queued[] = [];
      for (const item of queued) {
        try {
          await api.sendFeedback(item.kind, item.text, item.context);
        } catch {
          left.push(item);
        }
      }
      writeQueue(left);
      if (left.length < queued.length) {
        setToast(`Sent ${queued.length - left.length} saved note(s)`);
        window.setTimeout(() => setToast(null), 2500);
      }
    })();
  }, []);

  const context = () => ({
    view: note ? "editor" : view,
    classId: classId ?? null,
    noteId: note?.id ?? null,
    path: location.pathname,
    appVersion: "notedawg-web",
    online: navigator.onLine,
    screen: `${window.innerWidth}x${window.innerHeight}`,
  });

  const send = async () => {
    const body = text.trim();
    if (!body) return;
    setSending(true);
    const payload: Queued = { kind, text: body, context: context() };
    try {
      await api.sendFeedback(payload.kind, payload.text, payload.context);
      setToast("Thanks, logged it");
    } catch {
      writeQueue([...readQueue(), payload]);
      setToast("Saved, will send when back online");
    } finally {
      setSending(false);
      setText("");
      setOpen(false);
      window.setTimeout(() => setToast(null), 2500);
    }
  };

  return (
    <>
      {!open && (
        <button
          className="feedback-fab"
          onClick={() => setOpen(true)}
          title="Tell Claude what is broken or missing"
          aria-label="Send feedback"
        >
          Feedback
        </button>
      )}

      {open && (
        <div className="feedback-sheet" role="dialog" aria-label="Send feedback">
          <div className="feedback-kinds">
            {KINDS.map((k) => (
              <button
                key={k.id}
                className={"btn small" + (kind === k.id ? " primary" : " ghost")}
                onClick={() => setKind(k.id)}
              >
                {k.label}
              </button>
            ))}
          </div>
          <textarea
            className="feedback-text"
            autoFocus
            rows={3}
            maxLength={2000}
            placeholder="What happened? A half sentence is plenty."
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) void send();
              if (e.key === "Escape") setOpen(false);
            }}
          />
          <div className="feedback-actions">
            <button className="btn ghost small" onClick={() => setOpen(false)}>
              Cancel
            </button>
            <button
              className="btn primary small"
              disabled={sending || !text.trim()}
              onClick={() => void send()}
            >
              {sending ? "Sending..." : "Send"}
            </button>
          </div>
        </div>
      )}

      {toast && <div className="feedback-toast">{toast}</div>}
    </>
  );
}
