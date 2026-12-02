/*
 * ShareView (v1.8): what someone sees when they open a share link.
 *
 * This renders BEFORE the login gate: the link is the credential, so a guest
 * never signs in. They get a landing card first (what the file is, whether
 * they can edit, when the link dies) and only mount the editor when they
 * choose to, which keeps a heavy editor off the wire for a mistaken click.
 *
 * Coauthoring needs no work here: the server hands guests the same
 * document.key the owner uses, so Document Server pairs the sessions.
 */
import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";

declare global {
  interface Window {
    DocsAPI?: {
      DocEditor: new (id: string, config: unknown) => { destroyEditor?: () => void };
    };
  }
}

const GUEST_ID_KEY = "nd_guest_id";
const GUEST_NAME_KEY = "nd_guest_name";

/* A stable per-browser id so Document Server shows the same person across
   reloads during a coauthoring session. Not a credential: the share link is. */
function guestId(): string {
  try {
    let id = localStorage.getItem(GUEST_ID_KEY);
    if (!id) {
      id = "guest-" + Math.random().toString(36).slice(2, 10);
      localStorage.setItem(GUEST_ID_KEY, id);
    }
    return id;
  } catch {
    return "guest-" + Math.random().toString(36).slice(2, 10);
  }
}

function loadApiScript(dsUrl: string): Promise<void> {
  if (window.DocsAPI) return Promise.resolve();
  const src = `${dsUrl.replace(/\/$/, "")}/web-apps/apps/api/documents/api.js`;
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error("could not reach DAWG OFFICE"));
    document.head.appendChild(s);
  });
}

interface Info {
  file: { name: string; ext: string; version: number };
  mode: "view" | "edit";
  expiresAt: number;
  label: string | null;
}

export function ShareView({ shareId }: { shareId: string }) {
  const [info, setInfo] = useState<Info | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(() => {
    try {
      return localStorage.getItem(GUEST_NAME_KEY) || "";
    } catch {
      return "";
    }
  });
  const editorRef = useRef<{ destroyEditor?: () => void } | null>(null);
  const mountId = "dawg-office-share-mount";

  useEffect(() => {
    let disposed = false;
    (async () => {
      try {
        const data = await api.shareInfo(shareId);
        if (!disposed) setInfo(data as Info);
      } catch {
        if (!disposed) {
          setError("This share link is not valid. It may have been revoked or expired.");
        }
      }
    })();
    return () => {
      disposed = true;
    };
  }, [shareId]);

  useEffect(
    () => () => {
      try {
        editorRef.current?.destroyEditor?.();
      } catch {
        /* already gone */
      }
    },
    []
  );

  const openEditor = async () => {
    setOpening(true);
    setError(null);
    try {
      const trimmed = name.trim();
      try {
        if (trimmed) localStorage.setItem(GUEST_NAME_KEY, trimmed);
      } catch {
        /* private mode: the name just will not persist */
      }
      const { config, dsUrl } = await api.shareSession(shareId, {
        guestId: guestId(),
        guestName: trimmed || "Guest",
      });
      setOpen(true);
      await loadApiScript(dsUrl);
      if (!window.DocsAPI) throw new Error("editor API did not load");
      editorRef.current = new window.DocsAPI.DocEditor(mountId, config);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setOpen(false);
    } finally {
      setOpening(false);
    }
  };

  if (open) {
    return (
      <div className="office-view">
        <header className="office-head">
          <img className="lockup header" src="/brand/notedawg-lockup.png" alt="DAWG OFFICE" />
          <span className="office-title">{info?.file.name}</span>
          <span className="dim office-hint">
            {info?.mode === "edit" ? "You can edit; saves are kept as versions" : "View only"}
          </span>
        </header>
        <div id={mountId} className="office-mount" />
      </div>
    );
  }

  return (
    <div className="login-gate">
      <div className="login-card share-card">
        <img className="lockup" src="/brand/notedawg-lockup.png" alt="DAWG OFFICE" />
        {error && <p className="field-error">{error}</p>}
        {!info && !error && <p className="dim">Checking this link...</p>}
        {info && (
          <>
            <p className="share-file">{info.file.name}</p>
            <p className="dim">
              {info.mode === "edit"
                ? "Shared with you to edit."
                : "Shared with you to read."}
              {info.label ? ` ${info.label}` : ""}
            </p>
            <input
              type="text"
              placeholder="Your name (shown while editing)"
              aria-label="Your name"
              value={name}
              maxLength={40}
              onChange={(e) => setName(e.target.value)}
            />
            <button
              className="btn primary"
              onClick={() => void openEditor()}
              disabled={opening}
            >
              {opening ? "Opening..." : "Open document"}
            </button>
            <p className="dim share-legal">
              DAWG OFFICE is built on ONLYOFFICE and licensed under the GNU
              AGPL v3. As a network user you are entitled to the source of this
              build; ask Pat for the repository link.
            </p>
          </>
        )}
      </div>
    </div>
  );
}
