/*
 * App shell: login gate -> Library / CalendarView / NoteEditor, wrapped in a
 * top-level error boundary, with the SyncBadge always visible. v1.4: while
 * view === "live", LiveNotesView renders as a full-screen overlay ABOVE the
 * normal view so an open NoteEditor (and its running recorder inside
 * RecordBar) stays mounted underneath.
 */
import { Component, useEffect, useRef, useState } from "react";
import type { ErrorInfo, FormEvent, ReactNode } from "react";
import {
  ApiError,
  authLogin,
  authMe,
  authSetup,
  emitAuthChanged,
  hasAuthMarker,
  TOKEN_EVENT,
  TOKEN_REJECTED_KEY,
} from "./api/client";
import { startSyncLoop } from "./store/sync";
import { useApp } from "./state/appState";
import { Library } from "./views/Library";
import { CalendarView } from "./views/CalendarView";
import { LiveNotesView } from "./views/LiveNotesView";
import { NoteEditor } from "./views/NoteEditor";
import { SyncBadge } from "./components/SyncBadge";
import { Mascot } from "./components/Mascot";
import { FeedbackButton } from "./components/FeedbackButton";

class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state = { error: null as Error | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("[app] crashed", error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <div className="crash">
          <h1>NoteDawg hit an error</h1>
          <p className="dim">{String(this.state.error)}</p>
          <button className="btn primary" onClick={() => location.reload()}>
            Reload
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

/* "in" = session (or legacy token) accepted, show the app. */
type GateStatus = "checking" | "in" | "setup" | "login";

interface LoginGateProps {
  status: Exclude<GateStatus, "in">;
  /* authMe could not reach the server and this browser has never signed in */
  unreachable: boolean;
}

/*
 * LoginGate (v1.3): create-login card on first run, sign-in card afterward.
 * The password lives only in component state for the duration of the submit
 * request - it is never persisted anywhere; the HttpOnly cookie does the
 * remembering.
 */
function LoginGate({ status, unreachable }: LoginGateProps) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  /* Set by apiFetch when the server 401'd the session/token (api/client.ts). */
  const [rejectedMsg] = useState<string | null>(() => {
    try {
      return sessionStorage.getItem(TOKEN_REJECTED_KEY);
    } catch {
      return null;
    }
  });

  const isSetup = status === "setup";

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (pending) return;
    const name = username.trim();
    if (isSetup) {
      if (!name || name.length > 64) {
        setError("Pick a username (1-64 characters).");
        return;
      }
      if (password.length < 8) {
        setError("Password must be at least 8 characters.");
        return;
      }
      if (password !== confirm) {
        setError("Passwords do not match.");
        return;
      }
    } else if (!name || !password) {
      return;
    }
    setPending(true);
    setError(null);
    try {
      if (isSetup) await authSetup(name, password);
      else await authLogin(name, password);
      emitAuthChanged();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setError("Wrong username or password.");
      } else if (err instanceof ApiError && err.status === 409) {
        /* someone finished setup first; the re-check flips this to login */
        setError("A login already exists - sign in instead.");
        emitAuthChanged();
      } else if (err instanceof ApiError) {
        setError(err.message);
      } else {
        setError("Could not reach the server. Check the connection and retry.");
      }
    } finally {
      setPending(false);
    }
  };

  if (status === "checking") {
    return (
      <div className="login-gate">
        <div className="login-card">
          <img className="lockup" src="/brand/notedawg-lockup.png" alt="NoteDawg" />
          <div className="login-spinner" role="status" aria-label="Checking session" />
          <p className="dim">Checking session...</p>
        </div>
      </div>
    );
  }

  return (
    <div className="login-gate">
      <form className="login-card" onSubmit={(e) => void submit(e)}>
        <img className="lockup" src="/brand/notedawg-lockup.png" alt="NoteDawg" />
        {!isSetup && rejectedMsg && <p className="login-msg">{rejectedMsg}</p>}
        {!isSetup && unreachable && (
          <p className="login-msg">Could not reach the server - signing in needs a connection.</p>
        )}
        <p className="dim">
          {isSetup
            ? "First run: create the login for this NoteDawg."
            : "Sign in to open your notes."}
        </p>
        <input
          type="text"
          name="username"
          autoComplete="username"
          autoCapitalize="off"
          autoCorrect="off"
          placeholder="Username"
          aria-label="Username"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
        />
        <input
          type="password"
          name="password"
          autoComplete={isSetup ? "new-password" : "current-password"}
          placeholder={isSetup ? "Password (min 8 characters)" : "Password"}
          aria-label="Password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
        />
        {isSetup && (
          <input
            type="password"
            name="confirm-password"
            autoComplete="new-password"
            placeholder="Confirm password"
            aria-label="Confirm password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />
        )}
        {error && <p className="field-error">{error}</p>}
        <button
          className="btn primary"
          type="submit"
          disabled={pending || (!isSetup && (!username.trim() || !password))}
        >
          {pending
            ? isSetup
              ? "Creating..."
              : "Signing in..."
            : isSetup
              ? "Create login"
              : "Sign in"}
        </button>
      </form>
    </div>
  );
}

export function App() {
  const [gate, setGate] = useState<GateStatus>("checking");
  const [unreachable, setUnreachable] = useState(false);
  /* Guards against an out-of-order authMe response applying stale state. */
  const checkSeq = useRef(0);
  const note = useApp((s) => s.currentNote);
  const view = useApp((s) => s.view);
  const liveTarget = useApp((s) => s.liveTarget);

  useEffect(() => {
    const check = async () => {
      const seq = ++checkSeq.current;
      try {
        const me = await authMe();
        if (seq !== checkSeq.current) return;
        setUnreachable(false);
        setGate(me.loggedIn ? "in" : me.setupNeeded ? "setup" : "login");
      } catch {
        if (seq !== checkSeq.current) return;
        /* Server unreachable: a browser that has signed in before opens its
           cached notes offline; a fresh one waits at the login card. */
        if (hasAuthMarker()) {
          setUnreachable(false);
          setGate("in");
        } else {
          setUnreachable(true);
          setGate("login");
        }
      }
    };
    void check();
    const onAuthChanged = () => void check();
    window.addEventListener(TOKEN_EVENT, onAuthChanged);
    return () => window.removeEventListener(TOKEN_EVENT, onAuthChanged);
  }, []);

  useEffect(() => {
    if (gate !== "in") return;
    startSyncLoop((s) => useApp.setState({ syncState: s }));
    void useApp.getState().loadClasses();
  }, [gate]);

  return (
    <ErrorBoundary>
      <SyncBadge />
      {gate !== "in" ? (
        <LoginGate status={gate} unreachable={unreachable} />
      ) : note ? (
        <NoteEditor />
      ) : view === "calendar" ? (
        <CalendarView />
      ) : (
        <Library />
      )}
      {gate === "in" && view === "live" && liveTarget && <LiveNotesView />}
      {gate === "in" && !note && <Mascot />}
      {/* The editor renders its own Feedback button inside the toolbar,
          so the floating one would be a duplicate sitting over the page. */}
      {gate === "in" && !note && <FeedbackButton />}
    </ErrorBoundary>
  );
}
