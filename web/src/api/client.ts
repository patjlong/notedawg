/*
 * Typed REST client for the NoteDawg mini server (docs/API-CONTRACT.md).
 * apiFetch is the single transport: nd_session cookie (v1.3 login sessions)
 * plus a legacy bearer token from localStorage "nd_token" when one exists,
 * base URL from location.origin (the PWA is served by the same server).
 */
import type {
  Share,
  FileMeta,
  AgendaItem,
  ClassInfo,
  DocMeta,
  LiveSessionMeta,
  LiveState,
  Note,
  Page,
  PageBackground,
  RecordingMeta,
  ScheduleNow,
  TitleSuggestion,
  ScratchpadKind,
  MaterialsResponse,
  PupProposal,
  PupState,
} from "../types";

export const TOKEN_KEY = "nd_token";
export const TOKEN_EVENT = "nd-token-changed";
/* sessionStorage flag set when the server rejects the session/token; the
   LoginGate reads it to explain why the user is back at the gate. */
export const TOKEN_REJECTED_KEY = "nd_token_rejected";

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) ?? "";
}

/* A 401 outside /api/auth/* means the session (or a legacy token) is no
   longer accepted: flag why, drop the stale token, and send App back to the
   login gate via TOKEN_EVENT. Guarded by the flag itself so a burst of
   in-flight 401s only flags and dispatches once. */
function handleUnauthorized(): void {
  try {
    if (sessionStorage.getItem(TOKEN_REJECTED_KEY)) return;
    sessionStorage.setItem(
      TOKEN_REJECTED_KEY,
      "Session expired - please sign in again."
    );
  } catch {
    /* sessionStorage unavailable; the gate still appears */
  }
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(AUTH_OK_KEY);
  window.dispatchEvent(new Event(TOKEN_EVENT));
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/* Legacy compat: a stored nd_token still rides as a bearer; new logins rely
   on the nd_session cookie alone and never write one. The header is omitted
   entirely when no token exists so an empty bearer can never shadow a valid
   session cookie. */
function withAuth(init: RequestInit): RequestInit {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  /* credentials is explicit so the session cookie always rides, including
     when the request passes through the service worker. */
  return { ...init, headers, credentials: "same-origin" };
}

export function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  return fetch(location.origin + path, withAuth(init)).then((res) => {
    if (res.status === 401) handleUnauthorized();
    return res;
  });
}

/* Transport for /api/auth/* only: same credentials + legacy bearer, but a
   401 here is an expected answer (wrong password), never a reason to trip
   the global unauthorized handler. */
function authFetch(path: string, init: RequestInit = {}): Promise<Response> {
  return fetch(location.origin + path, withAuth(init));
}

async function errorFrom(res: Response): Promise<ApiError> {
  let msg = `HTTP ${res.status}`;
  try {
    const body: unknown = await res.json();
    if (
      body &&
      typeof body === "object" &&
      typeof (body as { error?: unknown }).error === "string"
    ) {
      msg = (body as { error: string }).error;
    }
  } catch {
    /* body was not JSON; keep the status message */
  }
  return new ApiError(res.status, msg);
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) throw await errorFrom(res);
  return res.json() as Promise<T>;
}

function jsonInit(method: "POST" | "PUT", body: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

/* ---- v1.3: login sessions (docs/API-CONTRACT.md) ---- */

export interface AuthMe {
  loggedIn: boolean;
  setupNeeded: boolean;
  username?: string;
}

/* localStorage marker meaning "this browser has signed in before". It lets
   the offline PWA open its cached notes when /api/auth/me is unreachable
   (the HttpOnly cookie itself cannot be read from JS). Never a credential;
   cleared on sign-out and on a real 401. */
const AUTH_OK_KEY = "nd_auth_ok";

export function hasAuthMarker(): boolean {
  return localStorage.getItem(AUTH_OK_KEY) === "1";
}

function clearRejectedFlag(): void {
  try {
    sessionStorage.removeItem(TOKEN_REJECTED_KEY);
  } catch {
    /* sessionStorage unavailable; the stale message is harmless */
  }
}

/* Gate refresh: App re-runs authMe when this fires (same event the 401
   handler uses). Called after login/setup succeeds and after sign-out. */
export function emitAuthChanged(): void {
  window.dispatchEvent(new Event(TOKEN_EVENT));
}

export async function authMe(): Promise<AuthMe> {
  const me = await authFetch("/api/auth/me").then((r) => json<AuthMe>(r));
  if (me.loggedIn) localStorage.setItem(AUTH_OK_KEY, "1");
  else localStorage.removeItem(AUTH_OK_KEY);
  return me;
}

/* First-run credential creation; 409 once auth.json exists. The password
   only ever lives in this request body - nothing is stored client-side. */
export async function authSetup(username: string, password: string): Promise<void> {
  const res = await authFetch("/api/auth/setup", jsonInit("POST", { username, password }));
  if (!res.ok) throw await errorFrom(res);
  localStorage.setItem(AUTH_OK_KEY, "1");
  clearRejectedFlag();
}

/* 401 on mismatch; the session cookie is set by the response on success. */
export async function authLogin(username: string, password: string): Promise<void> {
  const res = await authFetch("/api/auth/login", jsonInit("POST", { username, password }));
  if (!res.ok) throw await errorFrom(res);
  localStorage.setItem(AUTH_OK_KEY, "1");
  clearRejectedFlag();
}

/* Clears the session server-side (and the cookie via the response). Local
   auth state goes away even when the request fails, so the gate cannot
   silently pass again; a legacy token is dropped too - sign-out means out. */
export async function authLogout(): Promise<void> {
  try {
    await authFetch("/api/auth/logout", { method: "POST" });
  } finally {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(AUTH_OK_KEY);
    clearRejectedFlag();
  }
}

export const api = {
  getClasses(): Promise<ClassInfo[]> {
    return apiFetch("/api/classes").then((r) => json<ClassInfo[]>(r));
  },

  postClassSettings(classId: string, recordingAllowed: boolean): Promise<ClassInfo> {
    return apiFetch(
      `/api/classes/${classId}/settings`,
      jsonInit("POST", { recordingAllowed })
    ).then((r) => json<ClassInfo>(r));
  },

  getClassNotes(classId: string): Promise<Note[]> {
    return apiFetch(`/api/classes/${classId}/notes`).then((r) => json<Note[]>(r));
  },

  createNote(classId: string, title: string): Promise<Note> {
    return apiFetch(`/api/classes/${classId}/notes`, jsonInit("POST", { title })).then(
      (r) => json<Note>(r)
    );
  },

  getNote(noteId: string): Promise<Note> {
    return apiFetch(`/api/notes/${noteId}`).then((r) => json<Note>(r));
  },

  createPage(
    noteId: string,
    afterIndex: number,
    background?: PageBackground
  ): Promise<Page> {
    return apiFetch(
      `/api/notes/${noteId}/pages`,
      jsonInit("POST", background ? { afterIndex, background } : { afterIndex })
    ).then((r) => json<Page>(r));
  },

  getPage(pageId: string): Promise<Page> {
    return apiFetch(`/api/pages/${pageId}`).then((r) => json<Page>(r));
  },

  putPage(page: Page): Promise<Page> {
    return apiFetch(`/api/pages/${page.id}`, jsonInit("PUT", page)).then((r) =>
      json<Page>(r)
    );
  },

  getDocs(classId: string): Promise<DocMeta[]> {
    return apiFetch(`/api/classes/${classId}/docs`).then((r) => json<DocMeta[]>(r));
  },

  uploadDoc(
    classId: string,
    name: string,
    pages: number,
    data: ArrayBuffer
  ): Promise<DocMeta> {
    const q = `name=${encodeURIComponent(name)}&pages=${pages}`;
    return apiFetch(`/api/classes/${classId}/docs?${q}`, {
      method: "POST",
      body: data,
    }).then((r) => json<DocMeta>(r));
  },

  importDoc(
    noteId: string,
    docId: string,
    pageCount: number,
    pageSizes: [number, number][]
  ): Promise<{ pageIds: string[] }> {
    return apiFetch(
      `/api/notes/${noteId}/import`,
      jsonInit("POST", { docId, pageCount, pageSizes })
    ).then((r) => json<{ pageIds: string[] }>(r));
  },

  /* Raw Response on purpose: RecordBar inspects status codes (403 toast,
     retry policy) instead of throwing. */
  uploadRecording(
    noteId: string,
    opts: {
      classId: string;
      mime: string;
      durationSec: number;
      source: "ipad" | "laptop";
      startedAt: number;
    },
    blob: Blob
  ): Promise<Response> {
    const q =
      `classId=${encodeURIComponent(opts.classId)}` +
      `&mime=${encodeURIComponent(opts.mime)}` +
      `&durationSec=${Math.round(opts.durationSec)}` +
      `&source=${opts.source}` +
      `&startedAt=${Math.round(opts.startedAt)}`;
    return apiFetch(`/api/notes/${noteId}/recordings?${q}`, {
      method: "POST",
      body: blob,
    });
  },

  /* All recordings attached to a note, for tap-to-replay. */
  getNoteRecordings(noteId: string): Promise<RecordingMeta[]> {
    return apiFetch(`/api/notes/${noteId}/recordings`).then((r) =>
      json<RecordingMeta[]>(r)
    );
  },

  /* ---- v1.1: schedule + agenda ---- */

  getScheduleNow(): Promise<ScheduleNow> {
    return apiFetch("/api/schedule/now").then((r) => json<ScheduleNow>(r));
  },

  /* from/to are inclusive "YYYY-MM-DD"; omitting both = next 60 days. */
  getAgenda(from?: string, to?: string): Promise<AgendaItem[]> {
    const parts: string[] = [];
    if (from) parts.push(`from=${encodeURIComponent(from)}`);
    if (to) parts.push(`to=${encodeURIComponent(to)}`);
    const q = parts.length ? `?${parts.join("&")}` : "";
    return apiFetch(`/api/agenda${q}`).then((r) => json<AgendaItem[]>(r));
  },

  setAgendaDone(id: string, done: boolean): Promise<AgendaItem> {
    return apiFetch(`/api/agenda/${id}/done`, jsonInit("POST", { done })).then((r) =>
      json<AgendaItem>(r)
    );
  },

  /* ---- v1.4: live lecture notes ---- */

  /* Throws ApiError on any non-2xx (403 = class recording gate); the caller
     falls back to the plain recorder - live is enhancement, never a blocker. */
  liveStart(noteId: string, classId: string): Promise<{ liveId: string }> {
    return apiFetch("/api/live/start", jsonInit("POST", { noteId, classId })).then(
      (r) => json<{ liveId: string }>(r)
    );
  },

  /* Raw Response on purpose (same convention as uploadRecording): the live
     recorder owns the retry/degraded policy instead of throwing. seq counts
     up from 1; every blob is a COMPLETE standalone audio file. */
  liveChunk(liveId: string, seq: number, blob: Blob, mime: string): Promise<Response> {
    const q = `seq=${seq}&mime=${encodeURIComponent(mime)}`;
    return apiFetch(`/api/live/${liveId}/chunk?${q}`, {
      method: "POST",
      body: blob,
    });
  },

  liveState(liveId: string): Promise<LiveState> {
    return apiFetch(`/api/live/${liveId}/state`).then((r) => json<LiveState>(r));
  },

  liveStop(liveId: string): Promise<LiveSessionMeta> {
    return apiFetch(`/api/live/${liveId}/stop`, { method: "POST" }).then((r) =>
      json<LiveSessionMeta>(r)
    );
  },

  /* Sessions with status "live"; the Library polls this for its LIVE pill. */
  liveActive(): Promise<LiveSessionMeta[]> {
    return apiFetch("/api/live/active").then((r) => json<LiveSessionMeta[]>(r));
  },

  /* ---- v1.12: PUP ---- */

  pupState(classId: string): Promise<PupState> {
    return apiFetch(`/api/classes/${classId}/pup`).then((r) => json<PupState>(r));
  },

  pupProposals(noteId: string, status?: string): Promise<PupProposal[]> {
    const q = status ? `?status=${encodeURIComponent(status)}` : "";
    return apiFetch(`/api/notes/${noteId}/pup${q}`).then((r) =>
      json<PupProposal[]>(r)
    );
  },

  pupSetStatus(id: string, status: "kept" | "dismissed"): Promise<PupProposal> {
    return apiFetch(`/api/pup/${id}/status`, jsonInit("POST", { status })).then(
      (r) => json<PupProposal>(r)
    );
  },

  /* ---- v1.10: scratchpads + materials ---- */

  noteScratchpad(noteId: string, kind: ScratchpadKind): Promise<FileMeta> {
    return apiFetch(`/api/notes/${noteId}/scratchpad/${kind}`).then((r) =>
      json<FileMeta>(r)
    );
  },

  noteMaterials(noteId: string): Promise<MaterialsResponse> {
    return apiFetch(`/api/notes/${noteId}/materials`).then((r) =>
      json<MaterialsResponse>(r)
    );
  },

  /* ---- v1.9: in-app feedback ---- */

  sendFeedback(
    kind: string,
    text: string,
    context: Record<string, unknown>
  ): Promise<unknown> {
    return apiFetch("/api/feedback", jsonInit("POST", { kind, text, context }))
      .then((r) => json<unknown>(r));
  },

  /* ---- v1.8: sharing + coauthoring ---- */

  createShare(fileId: string, mode: "view" | "edit", days?: number): Promise<Share> {
    return apiFetch(`/api/files/${fileId}/shares`, jsonInit("POST", { mode, days }))
      .then((r) => json<Share>(r));
  },

  listShares(fileId: string): Promise<Share[]> {
    return apiFetch(`/api/files/${fileId}/shares`).then((r) => json<Share[]>(r));
  },

  revokeShare(shareId: string): Promise<Share> {
    return apiFetch(`/api/shares/${shareId}/revoke`, { method: "POST" })
      .then((r) => json<Share>(r));
  },

  /* Guest routes: no session, the link is the credential. */
  shareInfo(shareId: string): Promise<unknown> {
    return apiFetch(`/api/share/${shareId}`).then((r) => json<unknown>(r));
  },

  shareSession(
    shareId: string,
    guest: { guestId: string; guestName: string }
  ): Promise<{ config: unknown; dsUrl: string; mode: string }> {
    return apiFetch(`/api/share/${shareId}/session`, jsonInit("POST", guest))
      .then((r) => json<{ config: unknown; dsUrl: string; mode: string }>(r));
  },

  /* ---- v1.7: DAWG OFFICE editing ---- */

  /* Signed DocEditor config plus the Document Server origin to load it from. */
  officeSession(fileId: string): Promise<{ config: unknown; dsUrl: string; file: FileMeta }> {
    return apiFetch(`/api/files/${fileId}/office-session`, { method: "POST" })
      .then((r) => json<{ config: unknown; dsUrl: string; file: FileMeta }>(r));
  },

  /* ---- v1.6: class files + desktop editing ---- */

  listFiles(classId: string): Promise<FileMeta[]> {
    return apiFetch(`/api/classes/${classId}/files`).then((r) => json<FileMeta[]>(r));
  },

  uploadFile(classId: string, file: File): Promise<FileMeta> {
    const q = `?name=${encodeURIComponent(file.name)}`;
    return apiFetch(`/api/classes/${classId}/files${q}`, {
      method: "POST",
      body: file,
      headers: { "Content-Type": "application/octet-stream" },
    }).then((r) => json<FileMeta>(r));
  },

  /* Plain hrefs: the session cookie rides same-origin requests, so anchors
     and new tabs authenticate without a bearer header. */
  fileUrl(fileId: string): string {
    return `/api/files/${fileId}`;
  },

  filePreviewUrl(fileId: string): string {
    return `/api/files/${fileId}/preview.pdf`;
  },

  requestFileEdit(fileId: string): Promise<FileMeta> {
    return apiFetch(`/api/files/${fileId}/edit-request`, { method: "POST" })
      .then((r) => json<FileMeta>(r));
  },

  deleteFile(fileId: string): Promise<void> {
    return apiFetch(`/api/files/${fileId}`, { method: "DELETE" }).then(() => undefined);
  },

  /* ---- v1.5: new-note title suggestions ---- */

  /* Ranked title chips for the New note flow. classId biases agenda items
     toward the open class; the server returns at most 6, deduped by title. */
  getTitleSuggestions(classId?: string): Promise<TitleSuggestion[]> {
    const q = classId ? `?classId=${encodeURIComponent(classId)}` : "";
    return apiFetch(`/api/suggest/titles${q}`)
      .then((r) => json<{ suggestions: TitleSuggestion[] }>(r))
      .then((body) => body.suggestions);
  },
};

/* ---- recording playback: authenticated blob -> object URL ----
 *
 * An <audio> element cannot attach the Authorization header, and the API
 * contract forbids putting the token in a URL, so Range streaming straight
 * off GET /api/recordings/<id> is not an option for playback. Instead the
 * whole blob is fetched once through apiFetch and played from an object URL.
 *
 * The cache is MEMORY-ONLY on purpose: the IndexedDB schema is frozen at
 * version 1 (no "recblobs" store without a version bump), so a ~50MB
 * 75-minute lecture costs one fetch per session on first replay use.
 * That re-fetch-per-session tradeoff is acceptable on the tailnet.
 */
const recUrlCache = new Map<string, string>();
const recUrlInflight = new Map<string, Promise<string>>();

/* Resolves to a same-session object URL for the recording's audio blob,
   cached per recording id. Concurrent callers share one fetch. */
export function recordingUrl(recId: string): Promise<string> {
  const cached = recUrlCache.get(recId);
  if (cached) return Promise.resolve(cached);
  const inflight = recUrlInflight.get(recId);
  if (inflight) return inflight;
  const p = apiFetch(`/api/recordings/${recId}`)
    .then(async (res) => {
      if (!res.ok) {
        throw new ApiError(res.status, `recording download failed (HTTP ${res.status})`);
      }
      const url = URL.createObjectURL(await res.blob());
      recUrlCache.set(recId, url);
      return url;
    })
    .finally(() => {
      recUrlInflight.delete(recId);
    });
  recUrlInflight.set(recId, p);
  return p;
}

/* Frees every cached recording object URL. Called when the note closes. */
export function revokeRecordingUrls(): void {
  for (const url of recUrlCache.values()) URL.revokeObjectURL(url);
  recUrlCache.clear();
}

export type { RecordingMeta };
