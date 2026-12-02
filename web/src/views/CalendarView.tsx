/*
 * CalendarView: agenda list grouped by day (docs/API-CONTRACT.md v1.1).
 * Default window is the next 30 days; prev/next steps through calendar
 * months (offset 0 = the rolling 30-day window). Overdue-and-not-done
 * items are pinned at the top. Data comes from the zustand store, which
 * hydrates instantly from the localStorage cache and refreshes online.
 */
import { useEffect, useState } from "react";
import { useApp } from "../state/appState";
import type { AgendaItem } from "../types";

const DAY_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTH_NAMES = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];
const MONTH_FULL = [
  "January", "February", "March", "April", "May", "June",
  "July", "August", "September", "October", "November", "December",
];

/* Days of lookback fetched in the default window so overdue items appear. */
const OVERDUE_LOOKBACK_DAYS = 14;
const DEFAULT_WINDOW_DAYS = 30;

function toDateStr(d: Date): string {
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

function addDays(d: Date, days: number): Date {
  const next = new Date(d);
  next.setDate(next.getDate() + days);
  return next;
}

/* "2026-09-01" -> "Mon Sep 1" (parsed as a local date, never UTC). */
function dayHeader(dateStr: string): string {
  const [y, m, d] = dateStr.split("-").map(Number);
  const date = new Date(y, m - 1, d);
  return `${DAY_NAMES[date.getDay()]} ${MONTH_NAMES[date.getMonth()]} ${date.getDate()}`;
}

/* "13:05" -> "1:05 PM"; anything unexpected passes through untouched. */
export function fmtTime(t: string): string {
  const match = /^(\d{1,2}):(\d{2})$/.exec(t);
  if (!match) return t;
  const h = Number(match[1]);
  const suffix = h >= 12 ? "PM" : "AM";
  const h12 = h % 12 === 0 ? 12 : h % 12;
  return `${h12}:${match[2]} ${suffix}`;
}

function fmtPoints(points: number): string {
  const n = Number.isInteger(points) ? String(points) : String(Math.round(points * 10) / 10);
  return `${n} pts`;
}

const KIND_LABEL: Record<AgendaItem["kind"], string> = {
  assignment: "Assignment",
  quiz: "Quiz",
  exam: "Exam",
  event: "Event",
  "lecture-action": "Action",
};

function isOverdue(item: AgendaItem, todayStr: string, nowHHMM: string): boolean {
  if (item.done) return false;
  if (item.date < todayStr) return true;
  return item.date === todayStr && item.time !== null && item.time < nowHHMM;
}

interface CalWindow {
  from: string;      // fetch range start (inclusive)
  to: string;        // fetch range end (inclusive)
  dispFrom: string;  // day-group display range start
  label: string;
}

function computeWindow(offset: number, today: Date): CalWindow {
  if (offset === 0) {
    return {
      from: toDateStr(addDays(today, -OVERDUE_LOOKBACK_DAYS)),
      to: toDateStr(addDays(today, DEFAULT_WINDOW_DAYS)),
      dispFrom: toDateStr(today),
      label: "Next 30 days",
    };
  }
  const first = new Date(today.getFullYear(), today.getMonth() + offset, 1);
  const last = new Date(first.getFullYear(), first.getMonth() + 1, 0);
  const from = toDateStr(first);
  return {
    from,
    to: toDateStr(last),
    dispFrom: from,
    label: `${MONTH_FULL[first.getMonth()]} ${first.getFullYear()}`,
  };
}

function AgendaRow({ item }: { item: AgendaItem }) {
  const classes = useApp((s) => s.classes);
  const setAgendaDone = useApp((s) => s.setAgendaDone);

  const cls = item.classId ? classes.find((c) => c.id === item.classId) : undefined;

  /* Every item is checkable. Canvas assignments auto-check when the worker
     sees a submission, but Pat can always check or uncheck by hand (e.g. an
     in-class quiz Canvas never sees, or an accidental tick). The row itself
     is a div; only the title links out, so the checkbox never fights the
     anchor for the tap. */
  const title = item.url ? (
    <a
      className="agenda-title-link"
      href={item.url}
      target="_blank"
      rel="noopener noreferrer"
    >
      {item.title}
    </a>
  ) : (
    item.title
  );

  return (
    <div className={`agenda-item${item.done ? " done" : ""}`}>
      <label
        className="agenda-done"
        aria-label={item.done ? "Mark not done" : "Mark done"}
      >
        <input
          type="checkbox"
          checked={item.done}
          onChange={(e) => void setAgendaDone(item.id, e.target.checked)}
        />
      </label>
      <span className={`kind-chip ${item.kind}`}>{KIND_LABEL[item.kind]}</span>
      {cls && <span className="class-dot" style={{ background: cls.color }} />}
      <span className="agenda-title">{title}</span>
      <span className="agenda-meta">
        {item.points !== null && <span>{fmtPoints(item.points)}</span>}
        {item.time !== null && <span>{fmtTime(item.time)}</span>}
      </span>
    </div>
  );
}

export function CalendarView() {
  const setView = useApp((s) => s.setView);
  const agenda = useApp((s) => s.agenda);
  const agendaLoaded = useApp((s) => s.agendaLoaded);
  const loadAgenda = useApp((s) => s.loadAgenda);

  const [offset, setOffset] = useState(0);

  const today = new Date();
  const todayStr = toDateStr(today);
  const nowHHMM =
    `${String(today.getHours()).padStart(2, "0")}:${String(today.getMinutes()).padStart(2, "0")}`;
  const win = computeWindow(offset, today);

  useEffect(() => {
    void loadAgenda(win.from, win.to);
    const onOnline = () => void loadAgenda(win.from, win.to);
    window.addEventListener("online", onOnline);
    return () => window.removeEventListener("online", onOnline);
  }, [loadAgenda, win.from, win.to]);

  const sortItems = (a: AgendaItem, b: AgendaItem) =>
    a.date < b.date ? -1 : a.date > b.date ? 1 :
    (a.time ?? "99:99") < (b.time ?? "99:99") ? -1 :
    (a.time ?? "99:99") > (b.time ?? "99:99") ? 1 :
    a.title.localeCompare(b.title);

  const overdue = agenda
    .filter((it) => isOverdue(it, todayStr, nowHHMM))
    .sort(sortItems);
  const overdueIds = new Set(overdue.map((it) => it.id));

  const windowed = agenda
    .filter((it) => it.date >= win.dispFrom && it.date <= win.to && !overdueIds.has(it.id))
    .sort(sortItems);

  const groups: { date: string; items: AgendaItem[] }[] = [];
  for (const item of windowed) {
    const last = groups[groups.length - 1];
    if (last && last.date === item.date) last.items.push(item);
    else groups.push({ date: item.date, items: [item] });
  }

  const empty = agendaLoaded && overdue.length === 0 && groups.length === 0;

  return (
    <div className="calendar">
      <header className="cal-head">
        <button className="btn ghost" onClick={() => setView("library")}>
          Back
        </button>
        <h2 className="cal-title">{win.label}</h2>
        <div className="cal-nav">
          {offset !== 0 && (
            <button className="btn ghost" onClick={() => setOffset(0)}>
              Today
            </button>
          )}
          <button
            className="btn ghost"
            aria-label="Previous month"
            onClick={() => setOffset((o) => o - 1)}
          >
            {"‹"}
          </button>
          <button
            className="btn ghost"
            aria-label="Next month"
            onClick={() => setOffset((o) => o + 1)}
          >
            {"›"}
          </button>
        </div>
      </header>

      {!agendaLoaded && <p className="dim">Loading agenda...</p>}

      {empty && (
        <p className="dim">Nothing on the calendar yet - the worker fills this in.</p>
      )}

      {overdue.length > 0 && (
        <section className="cal-section">
          <h3 className="cal-day overdue-head">Overdue</h3>
          <div className="agenda-list">
            {overdue.map((it) => (
              <AgendaRow key={it.id} item={it} />
            ))}
          </div>
        </section>
      )}

      {groups.map((g) => (
        <section key={g.date} className="cal-section">
          <h3 className="cal-day">{dayHeader(g.date)}</h3>
          <div className="agenda-list">
            {g.items.map((it) => (
              <AgendaRow key={it.id} item={it} />
            ))}
          </div>
        </section>
      ))}
    </div>
  );
}
