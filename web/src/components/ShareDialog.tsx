/*
 * ShareDialog (v1.8): create, copy and revoke share links for one file.
 *
 * Deliberately blunt about two things, because both are easy to get wrong and
 * expensive to discover late:
 *  - reach: the server is tailnet-only, so a link works for devices on Pat's
 *    tailnet, not the open internet;
 *  - licence: anyone else editing over the network is an AGPL network user,
 *    which obliges offering them the source of this build.
 */
import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { FileMeta, Share } from "../types";

function fmtDate(ms: number): string {
  return new Date(ms).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}

export function ShareDialog({ file, onClose }: { file: FileMeta; onClose: () => void }) {
  const [shares, setShares] = useState<Share[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setShares(await api.listShares(file.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [file.id]);

  useEffect(() => {
    void load();
  }, [load]);

  const shareUrl = (s: Share) => `${location.origin}/s/${s.shareId}`;

  const create = async (mode: "view" | "edit") => {
    setBusy(true);
    setError(null);
    try {
      const s = await api.createShare(file.id, mode);
      await load();
      await copy(s);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const copy = async (s: Share) => {
    const url = shareUrl(s);
    try {
      await navigator.clipboard.writeText(url);
      setCopied(s.shareId);
      window.setTimeout(() => setCopied(null), 2000);
    } catch {
      /* clipboard blocked: show the link so it can be copied by hand */
      window.prompt("Copy this share link", url);
    }
  };

  const revoke = async (s: Share) => {
    setBusy(true);
    try {
      await api.revokeShare(s.shareId);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const active = (shares ?? []).filter((s) => s.state === "active");

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h2>Share {file.name}</h2>
          <button className="btn ghost" onClick={onClose}>
            Close
          </button>
        </div>

        {error && <p className="field-error">{error}</p>}

        <section>
          <div className="share-actions">
            <button
              className="btn"
              disabled={busy}
              onClick={() => void create("view")}
              title="Anyone with the link can read this file"
            >
              Create view link
            </button>
            <button
              className="btn primary"
              disabled={busy}
              onClick={() => void create("edit")}
              title="Anyone with the link can edit; you both edit together live"
            >
              Create edit link
            </button>
          </div>
          <p className="dim">
            Links last 7 days and can be revoked any time. They work for devices
            on your tailnet, not the open internet.
          </p>
        </section>

        <section>
          {shares === null && <p className="dim">Loading links...</p>}
          {shares !== null && active.length === 0 && (
            <p className="dim">No active links for this file.</p>
          )}
          {active.map((s) => (
            <div className="share-row" key={s.shareId}>
              <div className="share-info">
                <span className="share-mode">{s.mode === "edit" ? "Edit" : "View"}</span>
                <span className="dim">
                  expires {fmtDate(s.expiresAt)}
                  {s.uses > 0 ? ` - opened ${s.uses}x` : " - not opened yet"}
                </span>
              </div>
              <div className="share-buttons">
                <button className="btn small ghost" onClick={() => void copy(s)}>
                  {copied === s.shareId ? "Copied" : "Copy link"}
                </button>
                <button className="btn small" disabled={busy} onClick={() => void revoke(s)}>
                  Revoke
                </button>
              </div>
            </div>
          ))}
        </section>

        <section>
          <p className="dim share-legal">
            Sharing an edit link makes that person a network user of DAWG
            OFFICE, which runs on ONLYOFFICE Document Server (AGPL v3). Under the
            AGPL that obliges offering them the corresponding source, so publish
            the repo before sharing widely. See LICENSING.md.
          </p>
        </section>
      </div>
    </div>
  );
}
