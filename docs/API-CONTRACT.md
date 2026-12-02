# NoteDawg API contract (v1)

Single source of truth for the mini server, the PWA, and the laptop worker.
Server: `server/server.py`, Python 3.9 stdlib only, `ThreadingHTTPServer` on
`127.0.0.1:8090`, exposed as `https://notes.example.com:8443` via
`tailscale serve`. Data model shapes: `web/src/types.ts`.

## Auth

Every `/api/*` request carries `Authorization: Bearer <token>`. Token lives in
`~/.notedawg/token` on the mini (one line). 401 on missing/mismatched token.
Static files (non-`/api/`) are served without auth so the PWA shell can load;
the app is unusable without the token, and the tailnet is the real perimeter.

## Storage layout on the mini (`~/notedawg-data/`)

```
classes.json               # ClassInfo[] (seeded; settings updates rewrite it)
notes/<noteId>.json        # Note
pages/<pageId>.json        # Page (server bumps rev, writes .bak of previous)
pages/<pageId>.json.bak
docs/<docId>.pdf           # uploaded PDF blob
docs/<docId>.json          # DocMeta
audio/<recId>.<ext>        # uploaded audio blob (ext from mime: m4a|webm|mp4)
audio/<recId>.json         # RecordingMeta
transcripts/<recId>.txt    # posted by the worker
```

All JSON writes are atomic: write `<file>.tmp`, then `os.replace`.

## Endpoints

| Method + path | Body → Response | Notes |
|---|---|---|
| GET `/api/health` | → `{ok:true, version, time}` | no auth required |
| GET `/api/classes` | → `ClassInfo[]` | |
| POST `/api/classes/<id>/settings` | `{recordingAllowed:bool}` → updated ClassInfo | **403 if `lockedOff`** |
| GET `/api/classes/<id>/notes` | → `Note[]` (sorted updatedAt desc) | |
| POST `/api/classes/<id>/notes` | `{title}` → new Note (server ids) | creates 1 blank page |
| GET `/api/notes/<id>` | → Note | |
| POST `/api/notes/<id>/pages` | `{afterIndex:number, background?:PageBackground}` → new Page | splices pageIds; default blank plain 612x792 |
| GET `/api/pages/<id>` | → Page | |
| PUT `/api/pages/<id>` | Page → stored Page | LWW: server sets `rev = stored.rev+1`, `updatedAt = now`; writes `.bak` first. Client-sent `rev` is ignored for conflict purposes (single user). |
| GET `/api/classes/<id>/docs` | → DocMeta[] | |
| POST `/api/classes/<id>/docs?name=<fn>&pages=<n>` | raw PDF bytes → DocMeta | streamed to disk in 1 MB reads |
| GET `/api/docs/<id>.pdf` | → PDF bytes | supports `Range` |
| POST `/api/notes/<id>/import` | `{docId}` → `{pageIds:[...]}` | appends one Page per PDF page (w/h from DocMeta? no: client sends `{docId, pageCount, pageSizes:[[w,h],...]}` because the server cannot parse PDFs with stdlib) |
| POST `/api/notes/<id>/recordings?classId=<id>&mime=<m>&durationSec=<s>&source=<ipad|laptop>&startedAt=<ms>` | raw audio bytes → RecordingMeta | **403 if class recording not allowed or lockedOff** (server-enforced) |
| GET `/api/recordings/<id>` | → audio bytes | supports `Range` |
| GET `/api/worker/pending` | → `{recordings: RecordingMeta[] (status=uploaded), docs: DocMeta[]}` | |
| POST `/api/recordings/<id>/transcript` | raw text → `{ok:true}` | sets status=transcribed |
| POST `/api/recordings/<id>/status` | `{status, styleNoteVaultPath?}` → RecordingMeta | worker sets noted/failed |
| DELETE `/api/recordings/<id>/blob` | → `{ok:true}` | manual cleanup; meta JSON stays |
| GET `/` and any non-/api path | static from `./dist` | SPA fallback to `index.html` |

Errors: JSON `{error: "<message>"}` with 400/401/403/404. CORS: same-origin
only (PWA is served by this server) - no CORS headers needed.

## PDF page-size note

The server never parses PDFs (stdlib only). The CLIENT extracts page count +
per-page sizes via pdf.js at import time and posts them; the worker extracts
them via pypdf if importing server-side (worker runs on the laptop where deps
are fine). `POST /docs` takes `pages` as a query param supplied by uploader.

## v1.1 additions: schedule, agenda, smart new-note (2026-08-28 evening)

### Class meeting blocks

`seed_classes.json` entries gain two fields (server carries them through /api/classes):
- `canvasCourseId`: number (Canvas course ID)
- `meeting`: `{days: [1..5 ISO weekday], start: "HH:MM", end: "HH:MM", room: string}` local America/New_York times, or null.

Existing classes.json on the server must be MIGRATED on boot: if a stored class lacks these fields, copy them from seed by id.

### Schedule endpoint

GET `/api/schedule/now` -> `{classId, className, room, until, suggestedTitle}` when now (America/New_York via zoneinfo, Python 3.9) falls within [start-20min, end] of a meeting block, else `{classId: null, next: {classId, className, room, startsAt}|null}` (next block within 12h today). suggestedTitle = "<CODE> lecture YYYY-MM-DD" where CODE is derived from the class name.

### Agenda

AgendaItem: `{id, date: "YYYY-MM-DD", time: "HH:MM"|null, classId|null, title, kind: "assignment"|"quiz"|"exam"|"event"|"lecture-action", points: number|null, url: string|null, source: "canvas"|"lecture", done: boolean, updatedAt}`. Storage: `agenda.json` (map id -> item), atomic writes.
- GET `/api/agenda?from=YYYY-MM-DD&to=YYYY-MM-DD` -> AgendaItem[] (inclusive; omit params = next 60 days from today)
- POST `/api/agenda/bulk` `{items: AgendaItem[]}` -> `{upserted: n}` (upsert by id; server stamps updatedAt)
- POST `/api/agenda/<id>/done` `{done: bool}` -> item

Worker builds canvas items each `run`: reads `~/.notedawg/canvas.json` (base_url, token) and calls Canvas REST v1 directly (urllib, GET only): per class with canvasCourseId, `/api/v1/courses/<id>/assignments?per_page=100&order_by=due_at` (paginate). Items: id `canvas-a<assignmentId>`, date/time from due_at converted to America/New_York, kind quiz if is_quiz_assignment or name contains quiz, exam if name contains exam/test/midterm/final, else assignment; url = html_url; points = points_possible. Also `/api/v1/calendar_events?type=event&context_codes[]=course_<id>&start_date=<today>&end_date=<+60d>` -> kind event, url = html_url. Skip items with no due date. Enable this integration with NOTEDAWG_CANVAS_HOST and configure its HTTPS origin.

A worker can post lecture-action items with source lecture, a null URL, and the class ID.

### Client

- CalendarView: entered from Library header button "Calendar". Agenda-list layout grouped by day (next 30 days default, month nav), each item: kind chip, class color dot, title, points, time; tapping an item with url opens the Canvas page in a new tab; lecture-action items get a done checkbox (POST done). Overdue-and-not-done floats to top.
- Smart New Note: Library and class view call GET /api/schedule/now on mount; when in-class (or within 20min before), the New note flow preselects that class and prefills suggestedTitle; the class view shows a subtle "Now: Data Systems until 11:15 - North Hall 204" banner.

## v1.2 additions: dedupe, replay support (2026-08-29)

- POST /api/classes/<id>/docs now hashes the body while streaming (sha256 in DocMeta); an upload identical to an existing doc in the same class returns the EXISTING DocMeta (idempotent), no duplicate stored.
- DELETE /api/docs/<id> removes a doc's blob + meta (cleanup of pre-dedupe duplicates).
- GET /api/notes/<id>/recordings -> RecordingMeta[] sorted startedAt asc (tap-to-replay).
- Recording blobs are KEPT after transcription (replay streams them back); DELETE /api/recordings/<id>/blob remains for manual cleanup.
- Service worker cache version is stamped per deploy by deploy.sh.

## v1.3 additions: login sessions (2026-08-31)

Replaces the token-paste UX. The bearer token REMAINS valid for API calls
(the worker and any script use it unchanged); sessions are a second,
user-facing way in.

- Credential store: ~/.notedawg/auth.json on the mini {username, salt, hash,
  iterations} using PBKDF2-HMAC-SHA256 (hashlib.pbkdf2_hmac, stdlib,
  600000 iterations). No auth.json = setup mode.
- Session store: ~/.notedawg/sessions.json map sessionId -> {createdAt,
  lastSeen, expiresAt} (90-day sliding expiry, refreshed on use; prune
  expired on write). Session ids from secrets.token_urlsafe(32).
- Cookie: nd_session, HttpOnly, Secure, SameSite=Lax, Path=/, Max-Age 90d.

Endpoints (no auth required for these three):
- GET /api/auth/me -> {loggedIn: bool, setupNeeded: bool, username?: string}
  (loggedIn true when a valid session cookie OR bearer token is presented)
- POST /api/auth/setup {username, password} -> 200 + session cookie. Only
  works while no auth.json exists; 409 afterward. Username 1-64 chars,
  password minimum 8 chars (400 otherwise).
- POST /api/auth/login {username, password} -> 200 + session cookie, 401 on
  mismatch. Constant-time compares (hmac.compare_digest on the derived hash).
- POST /api/auth/logout -> clears the session server-side + expires the cookie
  (requires session or token).

Auth check everywhere else: valid bearer token OR valid session cookie.
401 responses keep working as before for token clients; the PWA treats 401 as
"session expired, show login".

Client: TokenGate becomes LoginGate. On mount GET /api/auth/me: setupNeeded
-> create-login form (username, password, confirm; min 8 chars); else login
form (username + password). No credential ever stored client-side; the cookie
does the work. A legacy nd_token in localStorage keeps working (compat) but
new sign-ins do not create one. Settings modal keeps an advanced "API token"
field for the worker config only... no: Settings drops the token field
entirely; the token is server-side ops territory. Settings gains "Sign out".

## v1.4 additions: live lecture notes (2026-08-31)

While a recording is running, a Live view shows undergrad-style notes growing
in near-real-time: topics, definitions, keywords, deadlines, dates, events.
Fast path only; the polished Claude style notes + profiles still come from the
full recording after class.

### Model

LiveNote: {t: "MM:SS" (offset into the session), kind: "topic"|"definition"|
"keyword"|"deadline"|"date"|"event"|"note", text: string}
LiveSession meta: {liveId, noteId, classId, startedAt, status:
"live"|"stopped", lastSeq, consumedSeq}

Storage on the mini: live/<liveId>/meta.json, live/<liveId>/chunk-<seq>.<ext>
(each chunk a COMPLETE standalone audio file), live/<liveId>/notes.json
(LiveNote[] plus transcriptTail: last ~12 raw lines). Live chunks are purged
on session stop + 24h (the normal full-recording upload at stop is unchanged
and remains the replay/pipeline source).

### Endpoints (auth as usual)

- POST /api/live/start {noteId, classId} -> {liveId}; 403 if class recording
  is not allowed or lockedOff (same gate as recordings).
- POST /api/live/<liveId>/chunk?seq=N&mime=<m> raw audio -> {ok, lastSeq}.
  Chunks are complete files: the iPad client CYCLES MediaRecorder (stop/start
  every ~45s) instead of using timeslice, so every blob decodes standalone.
- GET /api/live/<liveId>/state -> {status, lastSeq, consumedSeq, notes,
  transcriptTail} (the app polls this ~8s in the Live view).
- POST /api/live/<liveId>/notes {notes: LiveNote[] (append), transcriptTail,
  consumedSeq} -> meta (worker only, in practice).
- POST /api/live/<liveId>/stop -> meta (status stopped).
- GET /api/live/active -> LiveSession meta[] with status live (Library shows
  a LIVE pill; any signed-in device can open the Live view of a session).
- GET /api/live/<liveId>/chunks?after=N -> [{seq, mime}] and
  GET /api/live/<liveId>/chunk/<seq> -> audio bytes (worker pulls).

### Live engines (laptop)

- `notedawg_worker.py record --class X` gains live mode BY DEFAULT (--no-live
  to disable): while recording locally it starts a live session, transcribes
  its own rolling WAV every ~45s directly on the GPU (no chunk upload; it IS
  the machine with the GPU), extracts LiveNotes, POSTs notes.
- `notedawg_worker.py live-watch [--poll 15]`: persistent loop for
  iPad-originated sessions: GET /api/live/active, pull unconsumed chunks,
  GPU-transcribe each, extract LiveNotes, POST notes + consumedSeq. Registered
  as a Windows logon task (schtasks) so it is always on.
- LiveNote extraction: local Ollama llama3.2 (bounded JSON extraction per the
  vault's local-Llama rule; runs archived under System/Local Llama Runs/ as a
  daily digest file, model left loaded during a session, unloaded after) with
  a deterministic regex fallback (dates, "due", "exam", "quiz", capitalized
  term + "is/means" definition patterns) when Ollama is unreachable. Notes are
  APPEND-ONLY and deduplicated by normalized text within a session.

### Client

- RecordBar in live mode: cycles complete segments, uploads each with seq,
  keeps every segment in IDB until the final assembled full-recording upload
  succeeds at stop (crash-safety unchanged).
- New LiveNotesView: entered from a "Live" button on the RecordBar and from a
  LIVE pill on the Library; shows the class, elapsed time, notes list grouped
  with kind chips (deadline/date/event highlighted in rust), a small dimmed
  "latest transcript" tail underneath, auto-refresh ~8s, auto-scroll with a
  pause-on-manual-scroll rule, Back returns to the editor/library.

### Profiles (strengthened, worker skill side)

Profile extraction now explicitly includes PEOPLE: anyone speaking or spoken
about in a recording (professor, TA, guest, classmates by first name,
companies) gets/updates a profile under _profiles/people/ (professors keep
their richer professors/ profiles; people/ is for everyone else), sourced from
the transcript with dated Log bullets. Topics keep accumulating in the course
profile's "Topics so far".

## v1.5 additions: new-note title suggestions (2026-08-31)

The New note flow offers ranked title chips from three signals.

- Store: suggest-events.json {events: [{title, start: ms epoch, end: ms epoch|null}], updatedAt} - upcoming personal calendar events (next ~48h), REPLACED wholesale by each POST. The worker can post supplied events. The server does not contact a calendar provider.
- POST /api/suggest/events {events: [...]} -> {ok, count} (auth as usual; validates title non-empty, start int; caps 50).
- GET /api/suggest/titles?classId=<optional> -> {suggestions: [{title, source: "schedule"|"gcal"|"agenda", classId: string|null, reason: string}]}, max 6, deduped by title, ranked:
  1. live/soon class meeting block (existing schedule/now logic incl 20min early window): "<CODE> lecture YYYY-MM-DD"
  2. gcal event running now or starting within 2h (skip events whose title matches a class meeting already suggested, case-insensitive substring of the class code): "<event title> - YYYY-MM-DD"
  3. agenda items due within 7 days, not done, preferring the classId param when given (its items first): kind exam/quiz -> "<title> review", else "<title> notes"
  4. next class block today: "<CODE> lecture YYYY-MM-DD"
  All dates/times in America/New_York. reason is a short human string ("in class now", "starts 5:00 PM", "due Wed").
- Client: the New note flow (class view) calls GET /api/suggest/titles?classId=<current> when opened; renders up to 5 tappable chips under the title input; tapping fills the input (still editable); the existing scheduleNow auto-prefill stays and its chip renders first. Silently no chips on failure/offline.

## v1.6 additions: class files + desktop editing (2026-08-31)

Editable office documents (docx/xlsx/pptx/odt/ods/odp/txt/csv/rtf/pdf) stored
per class, versioned, editable on the desktop through ONLYOFFICE Desktop
Editors. Browser/iPad gets a PDF preview. Document Server (in-browser and
collaborative editing) is a later phase and changes none of this.

### Storage on the mini (files/)

- `files/<fileId>.json` FileMeta {id, classId, name, ext, version, size,
  createdAt, updatedAt, hasPreview, edit: {status, requestedAt, message}}
  where edit.status is "idle" | "requested" | "opened" | "saved" | "failed".
- `files/<fileId>-v<N>.<ext>` every version, oldest kept (history is cheap and
  a bad save must never destroy a document).
- `files/<fileId>-preview.pdf` optional render for browser viewing.

### Endpoints (auth as usual)

- GET  /api/classes/<id>/files -> FileMeta[] (updatedAt desc)
- POST /api/classes/<id>/files?name=<filename> raw bytes -> FileMeta (v1).
  Extension must be in the allowed set; 400 otherwise.
- GET  /api/files/<fileId>[?version=N] -> bytes (latest by default, Range ok)
- POST /api/files/<fileId>/version raw bytes -> FileMeta (version+1)
- DELETE /api/files/<fileId> -> {ok} (removes meta, all versions, preview)
- GET  /api/files/<fileId>/preview.pdf -> pdf bytes, 404 when hasPreview false
- POST /api/files/<fileId>/preview raw pdf -> FileMeta (worker uploads render)
- POST /api/files/<fileId>/edit-request -> FileMeta with edit.status
  "requested" (409 when a request is already in flight)
- GET  /api/files/edit-requests -> FileMeta[] with edit.status "requested"
  (the laptop worker polls this)
- POST /api/files/<fileId>/edit-status {status, message?} -> FileMeta

### Laptop worker: `files-watch`

Polls /api/files/edit-requests (~10s, folded into the same always-on process
as live-watch). For each request: mark "opened", download the latest version to
`<work_dir>/edit/<fileId>/<name>`, launch ONLYOFFICE Desktop Editors on it,
then watch the file's mtime. On each save: upload a new version, regenerate the
PDF preview (Word/Excel/PowerPoint COM on this laptop), mark "saved". The watch
ends when the editor process exits; failures mark "failed" with a message and
never delete the local copy. Preview generation also runs for any file that has
hasPreview false.

### Client

Files view per class (Library -> class -> "Files"): list with name, size,
version, updated; Upload button; per row Preview (opens the PDF preview),
Download, and "Edit on desktop" which POSTs an edit-request and then shows the
live edit.status ("Opening on your laptop...", "Saved as v3"). The Edit button
is desktop-only affordance but harmless on iPad: the file opens on the laptop
where the worker runs, which is stated in the button's title text.

## v1.7 additions: DAWG OFFICE bridge (2026-08-31)

Document Server (container on the mini, JWT on, tailnet-only at :8444) edits
NoteDawg files in the browser. Saves land as new versions in the SAME history
the desktop path writes to.

- POST `/api/files/<id>/office-session` (auth) -> `{config, dsUrl, file}`.
  `config` is a full ONLYOFFICE DocEditor config signed HS256 with the secret at
  `~/.dawg-office/jwt-secret` on the mini. `document.key` is `<fileId>-v<n>` so
  a new version is never served from Document Server's cache.
- GET `/api/office/dl/<ticket>` -> the current version's bytes. Document Server
  fetches this; the ticket is the authority (one file, one purpose, 24h).
- POST `/api/office/cb/<ticket>` -> Document Server's save callback. Status 2
  and 6 carry a URL, which the server downloads and stores as version+1, then
  answers `{"error":0}` as the protocol requires.

**Auth boundary.** These two routes skip the session gate because Document
Server has no session, but the callback **requires** a valid Document Server
JWT signature: the ticket reaches the browser inside the config, so it can
never be the sole authority on a write path. Verified: unsigned 403, forged
signature 403, unknown ticket 404.

**Networking.** Document Server reaches NoteDawg at
the callback origin set in `NOTEDAWG_OFFICE_SELF`, so
document traffic never leaves the mini. The browser separately loads the editor
from the tailnet URL. Both are env-overridable
(`NOTEDAWG_OFFICE_SELF`, `NOTEDAWG_OFFICE_DS_PUBLIC`).

Client: FilesView shows **Edit** for every editable type next to the existing
"Edit on desktop"; it opens `OfficeEditor`, which mounts the Document Server
editor in-app. Leaving the view destroys the editor, which flushes its pending
save through the callback.

## v1.8 additions: sharing + coauthoring (2026-09-01)

Share one file with someone else, view-only or editable, on a revocable link.
Document Server already coauthors: concurrent sessions on the same
`document.key` are coordinated by it, so sharing is an access-control problem,
not an editor problem.

### Reach, stated plainly

The server is published `tailnet only`. A share link therefore works for
devices on the operator's private network, not the public internet. Making it public would need
Tailscale Funnel, which is a separate deliberate decision: it exposes the
server publicly AND squarely triggers AGPL section 13. Not enabled here.

### Model

Share: `{shareId, fileId, classId, mode: "view"|"edit", label, createdAt,
expiresAt, revokedAt|null, lastUsedAt|null, uses}` in `shares.json`.
`shareId` is `secrets.token_urlsafe(24)`; it is the whole credential, so it is
long, revocable and expiring (default 7 days).

### Endpoints

- POST `/api/files/<id>/shares` (auth) `{mode, days?, label?}` -> Share
- GET `/api/files/<id>/shares` (auth) -> Share[] (active first, newest first)
- POST `/api/shares/<shareId>/revoke` (auth) -> Share
- GET `/api/share/<shareId>` (**no auth**) -> `{file: {name, ext, version},
  mode, expiresAt}` so the landing page can render before anyone commits to
  opening an editor. 404 for unknown, revoked or expired.
- POST `/api/share/<shareId>/session` (**no auth**) `{guestName?}` ->
  `{config, dsUrl, mode}`. Same signed DocEditor config as the owner path, with
  two differences: `permissions.edit` follows the share mode, and the user is a
  guest identity (stable per browser via `guestId`, so Document Server shows
  who is editing during coauthoring).

Guest sessions reuse the same ticket machinery for the document URL and save
callback, so a guest's save becomes a new version exactly like the owner's. A
`view` share mints a download ticket but its config sets `permissions.edit`
false and no `callbackUrl`, so it cannot write.

### Client

- `/s/<shareId>` renders before the login gate: a guest landing card (file
  name, mode, who it is from) and an Open button that mounts the editor.
- FilesView gains a Share action per file: create view/edit links, copy them,
  see active shares and revoke.
- Every share surface states the AGPL position: anyone else editing over the
  network is a network user under section 13, so the source of this build must
  be offered to them. See LICENSING.md.

## v1.9 additions: in-app feedback (2026-09-01)

Two weeks of real classroom use only pays off if the gripes get captured at the
moment they happen. A feedback button is always visible; one tap, a sentence,
done. Context is attached automatically so Pat never has to explain where he
was.

- Feedback: `{id, at, kind: "bug"|"idea"|"question"|"praise", text,
  context: {view, classId|null, noteId|null, path, appVersion, online,
  screen}, status: "new"|"triaged"|"done", triageNote|null, triagedAt|null}`
  in `feedback.json`.
- POST `/api/feedback` (auth) `{kind, text, context}` -> the stored item.
  Text is required, capped at 2000 chars; context is stored as sent, capped.
- GET `/api/feedback?status=new` (auth) -> Feedback[] newest first.
- POST `/api/feedback/<id>/status` (auth) `{status, triageNote?}` -> item.

Client: a small persistent button (bottom-left, clear of the corner mascot)
opens a compact sheet with kind chips and a text box. It fills context itself.
Offline, the note is queued in localStorage and sent on the next successful
load, because the moments worth capturing are exactly the ones where the
network just failed.

Loop: the notedawg-worker skill reads `status=new` each run, and Claude triages
into the vault and fixes what is quick. Notifications are deliberately quiet:
**one evening digest**, plus an immediate ping only for something that broke
during a class.
