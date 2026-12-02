import { useApp } from "../state/appState";

/* Always-visible online/queued indicator (top right, above everything). */
export function SyncBadge() {
  const { queued, online } = useApp((s) => s.syncState);
  const cls = online ? (queued > 0 ? "syncing" : "online") : "offline";
  const label = online
    ? queued > 0
      ? `Syncing ${queued}`
      : "Online"
    : queued > 0
      ? `Offline, ${queued} queued`
      : "Offline";
  return (
    <div className={`sync-badge ${cls}`} role="status" aria-live="polite">
      <span className="dot" />
      {label}
    </div>
  );
}
