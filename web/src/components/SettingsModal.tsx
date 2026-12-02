/*
 * Settings: per-class recording toggles (hidden entirely when lockedOff),
 * per-class "Pull for offline" prefetch, and sign out (v1.3 sessions; the
 * old token field is gone - the bearer token is server-side ops territory).
 */
import { useState } from "react";
import { api, ApiError, authLogout, emitAuthChanged } from "../api/client";
import { pullClass } from "../store/sync";
import { useApp } from "../state/appState";

type PullStatus = "idle" | "pulling" | "done" | "error";

interface SettingsModalProps {
  onClose(): void;
}

export function SettingsModal({ onClose }: SettingsModalProps) {
  const classes = useApp((s) => s.classes);
  const [message, setMessage] = useState<string | null>(null);
  const [pull, setPull] = useState<Record<string, PullStatus>>({});
  const [busyToggle, setBusyToggle] = useState<string | null>(null);
  const [signingOut, setSigningOut] = useState(false);

  /* authLogout clears local auth state even when the request fails, so the
     gate refresh always lands back on the login screen. */
  const signOut = async () => {
    setSigningOut(true);
    try {
      await authLogout();
    } catch (err) {
      console.error("[settings] logout request failed", err);
    } finally {
      emitAuthChanged();
    }
  };

  const toggleRecording = async (classId: string, next: boolean) => {
    setBusyToggle(classId);
    setMessage(null);
    try {
      const updated = await api.postClassSettings(classId, next);
      useApp.setState((s) => ({
        classes: s.classes.map((c) => (c.id === updated.id ? updated : c)),
      }));
    } catch (err) {
      if (err instanceof ApiError && err.status === 403) {
        setMessage("The server refused: recording is locked off for this class.");
      } else {
        setMessage(
          "Could not update the setting: " +
            (err instanceof Error ? err.message : String(err))
        );
      }
    } finally {
      setBusyToggle(null);
    }
  };

  const doPull = async (classId: string) => {
    setPull((p) => ({ ...p, [classId]: "pulling" }));
    try {
      await pullClass(classId);
      setPull((p) => ({ ...p, [classId]: "done" }));
    } catch (err) {
      console.error("[settings] pull failed", err);
      setPull((p) => ({ ...p, [classId]: "error" }));
    }
  };

  const pullLabel: Record<PullStatus, string> = {
    idle: "Pull for offline",
    pulling: "Pulling...",
    done: "Pulled",
    error: "Pull failed, retry",
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h2>Settings</h2>
          <button className="btn ghost" onClick={onClose}>
            Close
          </button>
        </div>

        <section>
          <h3>Classes</h3>
          {classes.length === 0 && <p className="dim">No classes loaded yet.</p>}
          {classes.map((c) => (
            <div className="settings-class" key={c.id}>
              <span className="class-dot" style={{ background: c.color }} />
              <span className="settings-class-name">{c.name}</span>
              {!c.lockedOff && (
                <label className="rec-toggle">
                  <input
                    type="checkbox"
                    checked={c.recordingAllowed}
                    disabled={busyToggle === c.id}
                    onChange={(e) => void toggleRecording(c.id, e.target.checked)}
                  />
                  Recording
                </label>
              )}
              <button
                className="btn small"
                disabled={(pull[c.id] ?? "idle") === "pulling"}
                onClick={() => void doPull(c.id)}
              >
                {pullLabel[pull[c.id] ?? "idle"]}
              </button>
            </div>
          ))}
        </section>

        <section>
          <h3>Account</h3>
          <button className="btn" disabled={signingOut} onClick={() => void signOut()}>
            {signingOut ? "Signing out..." : "Sign out"}
          </button>
        </section>

        {message && <p className="settings-msg">{message}</p>}
      </div>
    </div>
  );
}
