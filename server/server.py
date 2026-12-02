#!/usr/bin/env python3
"""server.py - NoteDawg mini server.

DOE architecture: this is Execution (deterministic). The PWA and the laptop
worker are the clients; docs/API-CONTRACT.md is the law; web/src/types.ts
defines the JSON shapes stored on disk.

Runs on the Mac mini with the stock /usr/bin/python3 (3.9.6), so this file is
Python 3.9 syntax and STDLIB ONLY on purpose - no pip installs, ever.

Config (env overrides):
  NOTEDAWG_PORT        port to bind on 127.0.0.1        (default 8090)
  NOTEDAWG_DATA        data directory                    (default ~/notedawg-data)
  NOTEDAWG_STATIC      static dir for the PWA            (default ./dist next to this file)
  NOTEDAWG_TOKEN_FILE  bearer token file                 (default ~/.notedawg/token)
                       (override exists so the self-test can run on a scratch token)
  NOTEDAWG_AUTH_DIR    login credential + session dir    (default ~/.notedawg)
                       (holds auth.json + sessions.json; override exists so the
                       self-test can run on a scratch dir)

Storage layout under the data dir (all JSON writes are tmp + os.replace):
  classes.json               ClassInfo[] (seeded from seed_classes.json on first boot;
                             v1.1 boot migration backfills canvasCourseId/meeting)
  agenda.json                map agendaItemId -> AgendaItem
  notes/<noteId>.json        Note
  pages/<pageId>.json        Page (+ .bak of the previous revision on every PUT)
  docs/<docId>.pdf|.json     uploaded PDF blob + DocMeta (v1.2: sha256 dedupe)
  audio/<recId>.<ext>|.json  uploaded audio blob + RecordingMeta
  transcripts/<recId>.txt    posted by the worker
  live/<liveId>/meta.json    LiveSession meta (v1.4)
  live/<liveId>/chunk-<seq>.<ext>  complete standalone audio chunks; purged
                             once the session has been stopped for 24h
  live/<liveId>/notes.json   {notes: LiveNote[], transcriptTail: string[]}

Auth (v1.3): Authorization: Bearer <token> OR a valid nd_session cookie on
every /api/* request except GET /api/health and the open auth endpoints
(GET /api/auth/me, POST /api/auth/setup, POST /api/auth/login; logout goes
through the normal gate). Static files skip auth (the tailnet is the real
perimeter). No CORS headers: the PWA is served same-origin by this server.
"""

import datetime
import base64
import hashlib
import urllib.parse
import urllib.request
import io
import json
import hmac
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import zipfile
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "1.14.0"
CHUNK = 1024 * 1024          # 1 MB streaming reads for uploads
SEND_CHUNK = 64 * 1024       # chunk size when streaming blobs back out
MAX_JSON_BODY = 32 * 1024 * 1024  # a Page full of strokes is still well under this
MAX_TRANSCRIPT = 64 * 1024 * 1024

# Windows consoles default to cp1252; note titles can be full of unicode.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Configuration

SCRIPT_DIR = Path(__file__).resolve().parent
HOST = os.environ.get("NOTEDAWG_HOST") or "127.0.0.1"
PORT = int(os.environ.get("NOTEDAWG_PORT", "8090"))
DATA_DIR = Path(os.environ.get("NOTEDAWG_DATA") or (Path.home() / "notedawg-data"))
STATIC_DIR = Path(os.environ.get("NOTEDAWG_STATIC") or (SCRIPT_DIR / "dist"))
# DAWG OFFICE editor bundle (ONLYOFFICE web-apps build, AGPL-3.0).
# Its own root so a 148 MB editor tree never rides in the PWA deploy.
OFFICE_DIR = Path(os.environ.get("NOTEDAWG_OFFICE")
                  or (Path.home() / "notedawg-office"))
# sdkjs editing engine. The editors request it at /sdkjs/... from the
# site root, so it gets its own root rather than living under /office/.
SDKJS_DIR = Path(os.environ.get("NOTEDAWG_SDKJS")
                 or (Path.home() / "notedawg-sdkjs"))
TOKEN_FILE = Path(os.environ.get("NOTEDAWG_TOKEN_FILE") or (Path.home() / ".notedawg" / "token"))
AUTH_DIR = Path(os.environ.get("NOTEDAWG_AUTH_DIR") or (Path.home() / ".notedawg"))

AUTH_FILE = AUTH_DIR / "auth.json"          # {username, salt, hash, iterations}
SESSIONS_FILE = AUTH_DIR / "sessions.json"  # sessionId -> {createdAt, lastSeen, expiresAt}

CLASSES_FILE = DATA_DIR / "classes.json"
AGENDA_FILE = DATA_DIR / "agenda.json"
SUGGEST_FILE = DATA_DIR / "suggest-events.json"
SUGGEST_EVENTS_CAP = 50       # personal-calendar events kept for suggestions
SUGGEST_MAX = 6               # title chips returned by /api/suggest/titles
NOTES_DIR = DATA_DIR / "notes"
PAGES_DIR = DATA_DIR / "pages"
DOCS_DIR = DATA_DIR / "docs"
FILES_DIR = DATA_DIR / "files"
AUDIO_DIR = DATA_DIR / "audio"
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
LIVE_DIR = DATA_DIR / "live"

SEED_FILE = SCRIPT_DIR / "seed_classes.json"

RECORDING_STATUSES = ("uploaded", "transcribed", "noted", "failed")

# v1.3 login sessions
PBKDF2_ITERATIONS = 600000
SALT_BYTES = 16
USERNAME_MAX = 64
PASSWORD_MIN = 8
SESSION_COOKIE = "nd_session"
SESSION_TTL_SEC = 90 * 24 * 3600          # cookie Max-Age: 90 days
SESSION_TTL_MS = SESSION_TTL_SEC * 1000   # sliding expiry window
SESSION_TOUCH_MS = 60 * 60 * 1000         # persist a sliding-expiry touch at
                                          # most hourly so cookie GETs stay cheap

AGENDA_KINDS = ("assignment", "quiz", "exam", "event", "lecture-action")
AGENDA_SOURCES = ("canvas", "lecture")
AGENDA_DEFAULT_DAYS = 60      # GET /api/agenda without params: today..today+60
PRECLASS_MIN = 20             # /api/schedule/now window opens 20 min early
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HHMM_RE = re.compile(r"^\d{2}:\d{2}$")

# v1.4 live lecture sessions
LIVE_NOTE_KINDS = ("topic", "definition", "keyword", "deadline", "date",
                   "event", "note")
LIVE_TAIL_LINES = 12                       # notes.json keeps the last N raw lines
LIVE_CHUNK_TTL_MS = 24 * 3600 * 1000       # chunks live 24h past session stop
LIVE_CHUNK_RE = re.compile(r"^chunk-(\d+)\.[A-Za-z0-9]+$")  # excludes .tmp files
MMSS_RE = re.compile(r"^\d{1,3}:[0-5]\d$")  # LiveNote offset "MM:SS"
EXT_MIME = {"m4a": "audio/mp4", "webm": "audio/webm", "mp4": "video/mp4"}

AUDIO_EXT = {
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "m4a",
    "audio/webm": "webm",
    "video/mp4": "mp4",
}

ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")  # path ids never contain separators

# One writer at a time for read-modify-write sequences (single user; cheap).
LOCK = threading.Lock()

TOKEN = None  # type: Optional[str]


class ApiError(Exception):
    """Raise anywhere in a handler to send a JSON error response."""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ---------------------------------------------------------------------------
# Small helpers

def now_ms() -> int:
    return int(time.time() * 1000)


def new_id() -> str:
    return uuid.uuid4().hex


def read_json(path: Path) -> Optional[Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def write_json_atomic(path: Path, obj: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def copy_atomic(src: Path, dest: Path) -> None:
    """Copy src to dest through a tmp file so dest is never half-written."""
    tmp = dest.with_name(dest.name + ".tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def check_id(raw: str) -> str:
    if not ID_RE.match(raw):
        raise ApiError(400, "invalid id")
    return raw


def ext_for_mime(mime: str) -> str:
    base = mime.split(";")[0].strip().lower()
    return AUDIO_EXT.get(base, "m4a")


def find_audio_blob(rec_id: str) -> Optional[Path]:
    for p in AUDIO_DIR.glob(rec_id + ".*"):
        if p.suffix not in (".json", ".tmp") and p.is_file():
            return p
    return None


def find_doc_by_hash(class_id: str, sha256: str) -> Optional[Dict[str, Any]]:
    """Existing DocMeta with the same (classId, sha256), or None. Older
    metas that predate v1.2 have no sha256 field and never match."""
    for p in DOCS_DIR.glob("*.json"):
        meta = read_json(p)
        if (isinstance(meta, dict) and meta.get("classId") == class_id
                and meta.get("sha256") == sha256):
            return meta
    return None


def load_classes() -> List[Dict[str, Any]]:
    classes = read_json(CLASSES_FILE)
    return classes if isinstance(classes, list) else []


def find_class(classes: List[Dict[str, Any]], class_id: str) -> Optional[Dict[str, Any]]:
    for c in classes:
        if c.get("id") == class_id:
            return c
    return None


def get_class_or_404(class_id: str) -> Dict[str, Any]:
    cls = find_class(load_classes(), class_id)
    if cls is None:
        raise ApiError(404, "unknown class: %s" % class_id)
    return cls


_EASTERN = None  # cached ZoneInfo, loaded lazily so boot never needs tz data


def eastern_tz():
    """America/New_York via stdlib zoneinfo (Python 3.9 ships it). On macOS
    the system tz database is always there; on a bare Windows Python the
    tzdata pip package may be missing, so fail with a clear pointer."""
    global _EASTERN
    if _EASTERN is None:
        try:
            from zoneinfo import ZoneInfo
        except ImportError:
            raise ApiError(500, "zoneinfo unavailable: this server needs Python 3.9+")
        try:
            _EASTERN = ZoneInfo("America/New_York")
        except Exception as e:
            raise ApiError(500, "America/New_York tz data unavailable (%s); "
                                "on Windows run: pip install tzdata" % e)
    return _EASTERN


def eastern_now() -> datetime.datetime:
    return datetime.datetime.now(eastern_tz())


def class_code(name: str) -> str:
    """'DS 210 - Data Systems' -> 'DS 210'."""
    m = re.match(r"^([A-Za-z]+)\s*(\d+)", name or "")
    if m:
        return "%s %s" % (m.group(1).upper(), m.group(2))
    return (name or "").strip()


def schedule_blocks(now: datetime.datetime):
    """Today's meeting blocks relative to `now` (ET): the block whose
    [start-PRECLASS_MIN, end] window contains now (later start wins a tie,
    that is the note Pat is about to take), plus not-yet-open blocks starting
    within 12h. Returns (current, upcoming) as (start_min, cls, meeting)."""
    now_min = now.hour * 60 + now.minute
    weekday = now.isoweekday()
    current = None
    upcoming = []
    for cls in load_classes():
        meeting = cls.get("meeting")
        if not isinstance(meeting, dict):
            continue
        if weekday not in (meeting.get("days") or []):
            continue
        try:
            start_min = parse_hhmm(meeting["start"])
            end_min = parse_hhmm(meeting["end"])
        except (KeyError, ValueError, AttributeError):
            continue
        if start_min - PRECLASS_MIN <= now_min <= end_min:
            if current is None or start_min > current[0]:
                current = (start_min, cls, meeting)
        elif now_min < start_min - PRECLASS_MIN and start_min - now_min <= 12 * 60:
            upcoming.append((start_min, cls, meeting))
    return current, upcoming


# --- DAWG OFFICE bridge (v1.7) ---------------------------------------------
# Separate browser, server, and callback origins support a private proxy or
# a Document Server container on the same host.
OFFICE_TICKETS_FILE = DATA_DIR / "office-tickets.json"
OFFICE_DS_PUBLIC = os.environ.get(
    "NOTEDAWG_OFFICE_DS_PUBLIC") or "http://127.0.0.1:8081"
# Where WE reach Document Server from this host. Distinct from
# OFFICE_DS_PUBLIC, which is the address the BROWSER uses over the tailnet.
OFFICE_DS_INTERNAL = os.environ.get(
    "NOTEDAWG_OFFICE_DS_INTERNAL") or "http://127.0.0.1:8081"
OFFICE_SELF = os.environ.get(
    "NOTEDAWG_OFFICE_SELF") or f"http://127.0.0.1:{PORT}"
OFFICE_JWT_FILE = Path(os.environ.get("NOTEDAWG_OFFICE_JWT_FILE")
                       or (Path.home() / ".dawg-office" / "jwt-secret"))
OFFICE_TICKET_TTL_MS = 24 * 60 * 60 * 1000   # a lecture-long editing session
OFFICE_DOC_TYPES = {
    "docx": "word", "doc": "word", "odt": "word", "rtf": "word", "txt": "word",
    "xlsx": "cell", "xls": "cell", "ods": "cell", "csv": "cell",
    "pptx": "slide", "ppt": "slide", "odp": "slide",
    "pdf": "pdf",
}


def office_secret():
    """The Document Server JWT secret, read from the mini. Never logged."""
    try:
        with io.open(OFFICE_JWT_FILE, "r", encoding="utf-8") as f:
            secret = f.read().strip()
    except (OSError, IOError):
        raise ApiError(503, "DAWG OFFICE is not configured on this server")
    if not secret:
        raise ApiError(503, "DAWG OFFICE JWT secret is empty")
    return secret


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def _b64u_decode(seg):
    pad = "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg + pad)


def jwt_sign(payload, secret):
    """Minimal HS256. Document Server rejects unsigned configs when JWT is on."""
    header = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"},
                              separators=(",", ":")).encode("utf-8"))
    body = _b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = header + b"." + body
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return (signing_input + b"." + _b64u(sig)).decode("ascii")


def jwt_verify(token, secret):
    """Return the payload of a valid HS256 token, or None."""
    try:
        header_b64, body_b64, sig_b64 = token.split(".")
    except (ValueError, AttributeError):
        return None
    signing_input = (header_b64 + "." + body_b64).encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input,
                        hashlib.sha256).digest()
    try:
        given = _b64u_decode(sig_b64)
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(expected, given):
        return None
    try:
        return json.loads(_b64u_decode(body_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def load_office_tickets():
    data = read_json(OFFICE_TICKETS_FILE)
    return data if isinstance(data, dict) else {}


def save_office_tickets(tickets):
    now = now_ms()
    fresh = {k: v for k, v in tickets.items()
             if isinstance(v, dict) and (v.get("expiresAt") or 0) > now}
    write_json_atomic(OFFICE_TICKETS_FILE, fresh)
    return fresh


FEEDBACK_FILE = DATA_DIR / "feedback.json"
FEEDBACK_KINDS = ("bug", "idea", "question", "praise")
FEEDBACK_MAX_TEXT = 2000


def load_feedback():
    data = read_json(FEEDBACK_FILE)
    return data if isinstance(data, dict) else {}


SHARES_FILE = DATA_DIR / "shares.json"
SHARE_DEFAULT_DAYS = 7
SHARE_MAX_DAYS = 90


def load_shares():
    data = read_json(SHARES_FILE)
    return data if isinstance(data, dict) else {}


def share_state(share):
    """active | revoked | expired, computed rather than stored so a share
    cannot drift out of sync with the clock."""
    if not isinstance(share, dict):
        return "expired"
    if share.get("revokedAt"):
        return "revoked"
    if (share.get("expiresAt") or 0) <= now_ms():
        return "expired"
    return "active"


def share_or_404(share_id):
    """Only ACTIVE shares resolve. Revoked and expired are indistinguishable
    from never-existed to whoever holds the link."""
    share = load_shares().get(share_id)
    if not isinstance(share, dict) or share_state(share) != "active":
        raise ApiError(404, "this share link is not valid")
    return share


def touch_share(share_id):
    """Record use. Best effort: a failed stat must never block an edit."""
    try:
        with LOCK:
            shares = load_shares()
            share = shares.get(share_id)
            if isinstance(share, dict):
                share["lastUsedAt"] = now_ms()
                share["uses"] = int(share.get("uses") or 0) + 1
                write_json_atomic(SHARES_FILE, shares)
    except Exception:
        pass


# PUP (Parallel Understanding Partner) writes nothing yet. Its identity is
# defined here anyway so that when it does, its paragraphs carry a stable author
# from the first one. ONLYOFFICE keys presence, cursor colour and change
# attribution on user.id, so this id must never change once it has authored
# anything: a shifting id fractures the history it is supposed to prove.
PUP_USER_ID = "pup"
PUP_USER_NAME = "PUP"

# The owner's id is likewise a stable constant, deliberately NOT derived from
# the username. Pat can rename himself without orphaning his own authorship.
OWNER_USER_ID = "owner"


def owner_display_name():
    """Account name for the editor's author list, with a neutral fallback."""
    auth = load_auth()
    name = (auth or {}).get("username") if isinstance(auth, dict) else None
    return (str(name).strip() or "Owner") if name else "Owner"


# ---------------------------------------------------------------------------
# Office session liveness (v1.12)
#
# Nothing on this server knew whether a document was open, so an agent could
# not tell when it was safe to touch one. Document Server has been reporting it
# all along inside the signed callback and the handler discarded it.
#
# FOUR states, not three. "draining" is the one that matters and the one an
# obvious implementation omits: when the last editor disconnects, DS posts
# status 1 with an empty user list and only THEN waits out its save delay
# before assembling the file. Treating that empty list as "closed" opens a
# window several seconds wide in which an append is silently overwritten by
# DS's own copy. That window opens on the most ordinary action there is,
# flipping from the shared tab back to Mine.

OFFICE_SETTLE_MS = 30000       # comfortably past DS's savetimeoutdelay
OFFICE_STALE_MS = 15 * 60000   # a session nobody has heard from is unknown


def office_block(meta):
    blk = meta.get("office")
    return blk if isinstance(blk, dict) else {}


def office_state(meta):
    """open | draining | closed | unknown, computed at read time.

    Never returns "closed" on a timer alone. Closed requires that a terminal
    callback (status 2 = saved, or 4 = closed unchanged) was actually seen AND
    that things have been quiet since, because a save error is the worst
    possible moment to declare a document free.
    """
    blk = office_block(meta)
    last = blk.get("lastCallbackAt") or 0
    if not last:
        return "unknown"          # never observed: assume nothing
    age = now_ms() - last
    if age > OFFICE_STALE_MS:
        return "unknown"
    if blk.get("openUsers"):
        return "open"
    if blk.get("drainingSince"):
        return "draining"
    if blk.get("closedAt") and age >= OFFICE_SETTLE_MS:
        return "closed"
    return "unknown"


def office_note_liveness(meta, body):
    """Record what the callback tells us. Best effort, never raises.

    Status 1 is Document Server's own liveness probe on this URL: if this
    handler throws, DS stops allowing the document to be edited at all. So
    every failure here is swallowed. Runs only AFTER the JWT is verified, so an
    unsigned callback can never write state.
    """
    try:
        status = body.get("status")
        blk = dict(office_block(meta))
        blk["lastCallbackAt"] = now_ms()
        blk["lastStatus"] = status
        if body.get("key"):
            blk["docKey"] = str(body.get("key"))[:120]

        if status == 1:
            users = body.get("users")
            if isinstance(users, list):
                # PUP is not a human occupant; it must not hold the door open.
                humans = [str(u) for u in users if str(u) != PUP_USER_ID]
            else:
                humans = list(blk.get("openUsers") or [])
                for act in (body.get("actions") or []):
                    if not isinstance(act, dict):
                        continue
                    uid = str(act.get("userid") or "")
                    if not uid or uid == PUP_USER_ID:
                        continue
                    if act.get("type") == 1 and uid not in humans:
                        humans.append(uid)
                    elif act.get("type") == 0 and uid in humans:
                        humans.remove(uid)
            blk["openUsers"] = humans
            if humans:
                blk["drainingSince"] = None
                blk["closedAt"] = None
                blk.setdefault("openedAt", now_ms())
            else:
                # The editors have gone but DS has NOT finished saving yet.
                blk["drainingSince"] = blk.get("drainingSince") or now_ms()
                blk["versionAtDrain"] = meta.get("version")
        elif status in (2, 4):
            blk["openUsers"] = []
            blk["drainingSince"] = None
            blk["closedAt"] = now_ms()
        elif status == 6:
            blk["lastSaveAt"] = now_ms()      # forcesave: still open
        elif status in (3, 7):
            blk["lastError"] = now_ms()       # save failed: change nothing else
        meta["office"] = blk
    except Exception as e:      # noqa: BLE001 - see docstring
        print("office liveness bookkeeping skipped: %s" % e, flush=True)
    return meta


def office_config_for(meta, ticket, *, can_edit, user_id, user_name):
    """The DocEditor config, shared by the owner and guest paths so both sides
    of a coauthoring session agree on document.key."""
    ext = (meta.get("ext") or "").lower()
    doc_type = OFFICE_DOC_TYPES.get(ext)
    if not doc_type:
        raise ApiError(400, "DAWG OFFICE cannot edit .%s files" % ext)
    config = {
        "document": {
            "fileType": ext,
            # identical for every participant on this version: that is what
            # lets Document Server put them in one coauthoring session
            "key": "%s-v%s" % (meta["id"], meta.get("version") or 1),
            "title": meta.get("name") or ("document." + ext),
            "url": "%s/api/office/dl/%s" % (OFFICE_SELF, ticket),
            "info": {"owner": user_name, "uploaded": str(meta.get("createdAt") or "")},
            # Spelled out rather than left to defaults: this is a full word
            # processor, and a silently reduced permission set is the kind of
            # thing that reads as "the app is limited" rather than "a flag is
            # off". Everything a single-owner document should allow is on.
            "permissions": {
                "edit": bool(can_edit),
                "chat": bool(can_edit),
                "comment": bool(can_edit),
                "copy": True,
                "download": True,
                "fillForms": bool(can_edit),
                "modifyContentControl": bool(can_edit),
                "modifyFilter": bool(can_edit),
                "print": True,
                "protect": bool(can_edit),
                "review": bool(can_edit),
            },
        },
        "documentType": doc_type,
        # THE IMPORTANT ONE. With no explicit type, Document Server sniffs the
        # viewport and serves its MOBILE editor on a narrow one. In the
        # split-pane scratchpad that meant a drastically cut-down toolbar that
        # looked like the app was limited, when it was only being mis-detected.
        # Pinning desktop keeps the full ribbon at any pane width.
        "type": "desktop",
        "editorConfig": {
            "lang": "en",
            "mode": "edit" if can_edit else "view",
            "user": {"id": user_id, "name": user_name},
            "customization": {
                "forcesave": True,
                "compactHeader": False,
                "compactToolbar": False,
                "toolbarNoTabs": False,
                "hideRightMenu": False,
                "hideRulers": False,
                "comments": True,
                "plugins": True,
                "macros": True,
                "autosave": True,
                "trackChanges": False,
                "help": True,
                "unit": "inch",
                "zoom": 100,
                # No "powered by" footer or feedback button inside DAWG OFFICE.
                "feedback": False,
                "goback": False,
            },
        },
    }
    if can_edit:
        # no callback on a view share: it must not be able to write at all
        config["editorConfig"]["callbackUrl"] = (
            "%s/api/office/cb/%s" % (OFFICE_SELF, ticket))
    config["token"] = jwt_sign(config, office_secret())
    return config


def mint_office_ticket(file_id):
    ticket = secrets.token_urlsafe(32)
    now = now_ms()
    with LOCK:
        tickets = load_office_tickets()
        tickets[ticket] = {"fileId": file_id, "createdAt": now,
                           "expiresAt": now + OFFICE_TICKET_TTL_MS}
        save_office_tickets(tickets)
    return ticket


def office_ticket_or_404(ticket):
    entry = load_office_tickets().get(ticket)
    if not isinstance(entry, dict):
        raise ApiError(404, "unknown or expired edit ticket")
    if (entry.get("expiresAt") or 0) <= now_ms():
        raise ApiError(404, "edit ticket has expired")
    return entry


FILE_EXTS = {"docx", "xlsx", "pptx", "doc", "xls", "ppt", "odt", "ods",
             "odp", "txt", "csv", "rtf", "pdf", "md"}
FILE_MIMES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf",
    "txt": "text/plain; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "rtf": "application/rtf",
}


def file_mime(ext):
    return FILE_MIMES.get(ext, "application/octet-stream")


def load_file_or_404(file_id):
    meta = read_json(FILES_DIR / (file_id + ".json"))
    if not isinstance(meta, dict):
        raise ApiError(404, "unknown file: %s" % file_id)
    return meta


def parse_hhmm(raw: str) -> int:
    """'HH:MM' -> minutes since midnight."""
    h, m = raw.split(":")
    return int(h) * 60 + int(m)


def load_agenda() -> Dict[str, Any]:
    agenda = read_json(AGENDA_FILE)
    return agenda if isinstance(agenda, dict) else {}


# ---------------------------------------------------------------------------
# Scratchpads (v1.10)
#
# Pat's split-pane vision: lecture materials on the left, a real word processor
# on the right instead of Word. Each note gets TWO scratchpad documents:
#
#   "mine"   - Pat types here. PUP is never given write access. This separation
#              is deliberate and load-bearing: it keeps authorship unambiguous
#              for academic integrity, and keeps course AI restrictions
#              enforced rather than something to remember mid-lecture.
#   "shared" - Pat and PUP both write, like two people in one document. This is
#              also creates an evidence trail for AI-assisted edits.
#
# They are ordinary files, so versioning, preview, sharing and the DAWG OFFICE
# editor bridge all work on them unchanged.

PUP_FILE = DATA_DIR / "pup.json"
PUP_KINDS = ("definition", "answer", "connection", "deadline", "correction")
PUP_MAX_TEXT = 400


def load_pup():
    data = read_json(PUP_FILE)
    return data if isinstance(data, dict) else {}


SCRATCHPAD_KINDS = ("mine", "shared")

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
    'officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/>'
    '</Relationships>'
)


def _xml_escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def blank_docx_bytes(first_line=""):
    """A minimal valid .docx, built with stdlib zipfile.

    Three parts is the whole OOXML minimum: content types, the root
    relationship, and the document body. ONLYOFFICE opens this fine and fills
    in defaults for everything omitted. Avoids shipping a binary template.
    """
    paras = ""
    if first_line:
        paras = ("<w:p><w:r><w:t xml:space=\"preserve\">%s</w:t></w:r></w:p>"
                 % _xml_escape(first_line))
    paras += "<w:p/>"
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>%s<w:sectPr/></w:body></w:document>' % paras
    )
    buf = io.BytesIO()
    # Fixed timestamp: identical input should produce identical bytes, so the
    # sha256 dedupe elsewhere in this server stays meaningful.
    zi_date = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in (("[Content_Types].xml", _CONTENT_TYPES),
                           ("_rels/.rels", _ROOT_RELS),
                           ("word/document.xml", document)):
            info = zipfile.ZipInfo(name, date_time=zi_date)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, body.encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Live shared notes (v1.14)

SHARED_DIR = DATA_DIR / "shared"
SHARED_BLOCK_KINDS = ("heading", "note", "definition", "deadline", "question",
                      "action", "quote")


def shared_path(note_id):
    return SHARED_DIR / (note_id + ".json")


def load_shared(note_id):
    doc = read_json(shared_path(note_id))
    if not isinstance(doc, dict):
        doc = {"noteId": note_id, "rev": 0, "updatedAt": 0, "blocks": []}
    doc.setdefault("blocks", [])
    return doc


def save_shared(doc):
    doc["rev"] = int(doc.get("rev") or 0) + 1
    doc["updatedAt"] = now_ms()
    SHARED_DIR.mkdir(parents=True, exist_ok=True)
    write_json_atomic(shared_path(doc["noteId"]), doc)
    return doc


def shared_to_markdown(doc):
    """Flatten for export and for the vault. Attribution is preserved because
    a reader months later needs to know which lines a model wrote."""
    out = []
    for b in doc.get("blocks") or []:
        text = (b.get("text") or "").strip()
        if not text:
            continue
        kind = b.get("kind")
        by = b.get("by")
        if kind == "heading":
            out.append("## " + text)
        elif kind == "deadline":
            out.append("- **Deadline:** " + text + ("  <!-- PUP -->" if by == "pup" else ""))
        elif kind == "question":
            out.append("- **Open question:** " + text)
        elif kind == "action":
            out.append("- [ ] " + text)
        elif kind == "definition":
            out.append("- **" + text.split(":")[0][:60] + "** "
                       + (text.split(":", 1)[1].strip() if ":" in text else ""))
        elif kind == "quote":
            out.append("> " + text)
        else:
            out.append("- " + text)
    return "\n".join(out) + "\n"


def pup_paragraph_xml(text, when=None):
    """One attributed paragraph, italic and in PUP's colour.

    Deliberately NOT w:ins tracked-changes: that needs settings.xml to enable
    revision display, which the minimal package this server generates does not
    have, and a tracked insertion nobody can see is worse than a visible note.
    A coloured italic run needs nothing but the w namespace, so it survives
    both the three-part package and the fuller one Document Server rewrites.
    """
    stamp = when or time.strftime("%H:%M")
    body = "PUP %s: %s" % (stamp, text)
    esc = (body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return (
        '<w:p><w:pPr><w:rPr><w:i/><w:color w:val="7A4BD8"/></w:rPr></w:pPr>'
        '<w:r><w:rPr><w:i/><w:color w:val="7A4BD8"/></w:rPr>'
        '<w:t xml:space="preserve">%s</w:t></w:r></w:p>' % esc
    )


def docx_append_paragraph(blob, paragraph_xml):
    """Return new .docx bytes with the paragraph added at the end of the body.

    The splice point is NOT simply before </w:body>. OOXML requires the
    body-level w:sectPr to be the LAST child, so inserting after it produces a
    file Word and Document Server both reject. Insert before the final
    top-level sectPr when there is one, and fall back to </w:body> when there
    is not, which is the case for a document this server generated and nothing
    has yet opened.
    """
    src = io.BytesIO(blob)
    with zipfile.ZipFile(src) as zin:
        names = zin.namelist()
        if "word/document.xml" not in names:
            raise ApiError(500, "scratchpad is not a readable .docx")
        parts = {n: zin.read(n) for n in names}

    doc = parts["word/document.xml"].decode("utf-8")
    cut = doc.rfind("<w:sectPr")
    if cut == -1:
        cut = doc.rfind("</w:body>")
    if cut == -1:
        raise ApiError(500, "scratchpad .docx has no body to append to")
    doc = doc[:cut] + paragraph_xml + doc[cut:]
    parts["word/document.xml"] = doc.encode("utf-8")

    out = io.BytesIO()
    # Same fixed timestamp as blank_docx_bytes so identical content still
    # hashes identically and the sha256 dedupe stays meaningful.
    zi_date = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in names:
            info = zipfile.ZipInfo(name, date_time=zi_date)
            info.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(info, parts[name])
    return out.getvalue()


def pup_append_to_shared(note_id, text):
    """Append one PUP line to the note's SHARED scratchpad.

    Refuses unless the document is provably closed. The failure this guards is
    silent: Document Server keeps its own copy from the moment it fetched the
    file, so anything written to v(n) during a live session is destroyed by the
    save that writes v(n+1) from DS's copy. No error, no log line, no version
    to point at. See office_state.
    """
    require_pup_for_note(note_id)
    meta = find_scratchpad(note_id, "shared")
    if not meta:
        raise ApiError(404, "this note has no shared scratchpad yet")
    file_id = meta["id"]

    # ONE lock around read, transform and write. Never route this through
    # h_file_version_post: that allocates the version and streams the blob
    # outside the lock, so two writers collide on the same path.
    with LOCK:
        meta = load_file_or_404(file_id)
        state = office_state(meta)
        if state != "closed":
            raise ApiError(409, "the shared scratchpad is open in DAWG OFFICE "
                                "(%s); PUP will add this when it closes" % state)
        version = int(meta["version"])
        src = FILES_DIR / ("%s-v%d.docx" % (file_id, version))
        if not src.exists():
            raise ApiError(404, "scratchpad content is missing")
        blob = docx_append_paragraph(src.read_bytes(), pup_paragraph_xml(text))
        new_version = version + 1
        dest = FILES_DIR / ("%s-v%d.docx" % (file_id, new_version))
        tmp = dest.with_name(dest.name + ".tmp")
        try:
            with io.open(tmp, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dest)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        meta["version"] = new_version
        meta["size"] = len(blob)
        meta["updatedAt"] = now_ms()
        meta["hasPreview"] = False
        write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
    print("pup: appended to %s as v%d" % (file_id[:8], new_version), flush=True)
    return {"fileId": file_id, "version": new_version}


def find_scratchpad(note_id, kind):
    """The existing scratchpad file record for this note+kind, or None."""
    for path in FILES_DIR.glob("*.json"):
        meta = read_json(path)
        if (isinstance(meta, dict)
                and meta.get("noteId") == note_id
                and meta.get("scratchpad") == kind):
            return meta
    return None


def load_note_or_404(note_id: str) -> Dict[str, Any]:
    note = read_json(NOTES_DIR / (note_id + ".json"))
    if note is None:
        raise ApiError(404, "unknown note: %s" % note_id)
    return note


def load_rec_or_404(rec_id: str) -> Dict[str, Any]:
    meta = read_json(AUDIO_DIR / (rec_id + ".json"))
    if meta is None:
        raise ApiError(404, "unknown recording: %s" % rec_id)
    return meta


# ---------------------------------------------------------------------------
# Live lecture sessions (v1.4)

def live_session_dir(live_id: str) -> Path:
    return LIVE_DIR / live_id


def load_live_or_404(live_id: str) -> Dict[str, Any]:
    meta = read_json(live_session_dir(live_id) / "meta.json")
    if not isinstance(meta, dict):
        raise ApiError(404, "unknown live session: %s" % live_id)
    return meta


def save_live_meta(meta: Dict[str, Any]) -> None:
    write_json_atomic(live_session_dir(str(meta["liveId"])) / "meta.json", meta)


def load_live_notes(live_id: str) -> Dict[str, Any]:
    """The notes.json store: {notes: LiveNote[], transcriptTail: string[]}.
    Anything missing or malformed reads as empty."""
    store = read_json(live_session_dir(live_id) / "notes.json")
    if not isinstance(store, dict):
        store = {}
    notes = store.get("notes")
    tail = store.get("transcriptTail")
    return {
        "notes": notes if isinstance(notes, list) else [],
        "transcriptTail": tail if isinstance(tail, list) else [],
    }


def normalize_live_text(text: str) -> str:
    """Dedupe key for LiveNote text: lowercase + collapsed whitespace."""
    return " ".join(text.lower().split())


def live_chunk_mime(meta: Dict[str, Any], seq: int, ext: str) -> str:
    """The mime a chunk was uploaded with (recorded in meta), falling back to
    the canonical mime for its file extension."""
    mimes = meta.get("chunkMimes")
    if isinstance(mimes, dict):
        stored = mimes.get(str(seq))
        if isinstance(stored, str) and stored:
            return stored
    return EXT_MIME.get(ext, "application/octet-stream")


def find_live_chunk(live_id: str, seq: int) -> Optional[Path]:
    for p in live_session_dir(live_id).glob("chunk-%d.*" % seq):
        if LIVE_CHUNK_RE.match(p.name) and p.is_file():
            return p
    return None


def purge_stale_live_chunks() -> None:
    """v1.4 retention: on ANY live mutation, delete the chunk files of every
    session stopped more than 24h ago. meta.json and notes.json always stay
    (the full-recording pipeline is the durable source; live chunks are only
    scratch input for the worker). Callers hold LOCK."""
    if not LIVE_DIR.is_dir():
        return
    cutoff = now_ms() - LIVE_CHUNK_TTL_MS
    for d in LIVE_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = read_json(d / "meta.json")
        if not isinstance(meta, dict) or meta.get("status") != "stopped":
            continue
        try:
            stopped_at = int(meta.get("stoppedAt") or meta.get("startedAt") or 0)
        except (TypeError, ValueError):
            continue
        if stopped_at <= 0 or stopped_at > cutoff:
            continue
        for p in d.glob("chunk-*"):  # includes stray .tmp leftovers on purpose
            try:
                os.unlink(p)
            except OSError:
                pass


def blank_page(note_id: str, w: float = 612, h: float = 792,
               background: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "id": new_id(),
        "noteId": note_id,
        "w": w,
        "h": h,
        "background": background or {"type": "blank", "style": "plain"},
        "strokes": [],
        "texts": [],
        "rev": 1,
        "updatedAt": now_ms(),
    }


def touch_note(note: Dict[str, Any]) -> None:
    note["updatedAt"] = now_ms()
    write_json_atomic(NOTES_DIR / (note["id"] + ".json"), note)


def parse_range(header: str, size: int) -> Optional[Tuple[int, int]]:
    """Parse a single-range 'bytes=a-b' header. Returns (start, end) inclusive,
    None when the header is malformed (RFC says: ignore and send 200), and
    raises 416 when the range is syntactically fine but unsatisfiable."""
    m = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    if m.group(1) == "":
        # suffix form: last N bytes
        n = int(m.group(2))
        if n == 0 or size == 0:
            raise ApiError(416, "unsatisfiable range")
        return (max(0, size - n), size - 1)
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) != "" else size - 1
    if start >= size or start > end:
        raise ApiError(416, "unsatisfiable range")
    return (start, min(end, size - 1))


def seed_data_dir() -> None:
    for d in (DATA_DIR, NOTES_DIR, PAGES_DIR, DOCS_DIR, FILES_DIR, AUDIO_DIR,
              TRANSCRIPTS_DIR, LIVE_DIR):
        d.mkdir(parents=True, exist_ok=True)
    seed = read_json(SEED_FILE)
    seed = seed if isinstance(seed, list) else []
    if not CLASSES_FILE.exists():
        write_json_atomic(CLASSES_FILE, seed)
        print("seeded classes.json (%d classes)" % len(seed), flush=True)
    else:
        migrate_classes(seed)


# ---------------------------------------------------------------------------
# PUP policy (v1.12)
#
# PUP is an AI listening to a lecture, so the same rules that govern recording
# govern it, and they are not the same in every class. This mirrors the
# recording pair rather than shipping one boolean:
#
#   pupAllowed    runtime toggle, defaults false everywhere.
#   pupLockedOff  can never be enabled. An operator can bar AI on course content.
#                 Like lockedOff, NOTHING in this file writes it: it is
#                 changeable only by editing classes.json on the mini. That is
#                 what makes "off" structural rather than a setting to flip.
#   aiUseLog      optional vault path for an AI use log.
#                 Read the value from class metadata.

def require_pup(class_id):
    """Fail closed. The `not cls.get(...)` phrasing is deliberate: a class
    record written before these fields existed denies PUP rather than
    defaulting it on, and the migration is not trusted to have run."""
    cls = get_class_or_404(class_id)
    if cls.get("pupLockedOff") or not cls.get("pupAllowed"):
        raise ApiError(403, "PUP is not enabled for this class")
    return cls


def require_pup_for_note(note_id):
    note = load_note_or_404(note_id)
    return require_pup(str(note.get("classId") or ""))


def pup_state_for_class(class_id):
    """Read-only view for the client, so the UI can explain itself instead of
    silently hiding a button."""
    cls = get_class_or_404(class_id)
    locked = bool(cls.get("pupLockedOff"))
    allowed = bool(cls.get("pupAllowed")) and not locked
    if locked:
        why = "PUP is barred in this class by its syllabus"
    elif not cls.get("pupAllowed"):
        why = "PUP is off for this class"
    else:
        why = None
    return {"classId": class_id, "allowed": allowed, "lockedOff": locked,
            "reason": why, "aiUseLog": cls.get("aiUseLog")}


def migrate_classes(seed: List[Dict[str, Any]]) -> None:
    """v1.1 boot migration: stored classes that predate canvasCourseId/meeting
    get those fields copied from the seed entry with the same id. Everything
    Pat may have changed at runtime (recordingAllowed, etc.) is preserved."""
    classes = load_classes()
    seed_by_id = {c.get("id"): c for c in seed}
    migrated = 0
    for cls in classes:
        src = seed_by_id.get(cls.get("id"))
        if src is None:
            continue
        for field in ("canvasCourseId", "meeting", "pupAllowed",
                      "pupLockedOff", "aiUseLog"):
            if field not in cls and field in src:
                cls[field] = src[field]
                migrated += 1
    if migrated:
        write_json_atomic(CLASSES_FILE, classes)
        print("migrated classes.json (%d fields backfilled from seed)" % migrated,
              flush=True)


def load_token() -> Optional[str]:
    try:
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        return tok or None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Login sessions (v1.3)

def hash_password(password: str, salt: bytes, iterations: int) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations).hex()


def load_auth() -> Optional[Dict[str, Any]]:
    auth = read_json(AUTH_FILE)
    return auth if isinstance(auth, dict) else None


def load_sessions() -> Dict[str, Any]:
    sessions = read_json(SESSIONS_FILE)
    return sessions if isinstance(sessions, dict) else {}


def session_expiry(sess: Any) -> int:
    """expiresAt of a stored session as int ms; 0 for anything malformed."""
    if not isinstance(sess, dict):
        return 0
    try:
        return int(sess.get("expiresAt") or 0)
    except (TypeError, ValueError):
        return 0


def save_sessions(sessions: Dict[str, Any]) -> None:
    """Persist the session map, dropping expired entries (prune on write).
    Callers hold LOCK around their read-modify-write."""
    now = now_ms()
    live = {sid: s for sid, s in sessions.items() if session_expiry(s) > now}
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    write_json_atomic(SESSIONS_FILE, live)


def session_cookie(session_id: str) -> str:
    return ("%s=%s; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=%d"
            % (SESSION_COOKIE, session_id, SESSION_TTL_SEC))


def clear_session_cookie() -> str:
    return ("%s=; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=0"
            % SESSION_COOKIE)


# ---------------------------------------------------------------------------
# HTTP handler

class Handler(BaseHTTPRequestHandler):
    server_version = "NoteDawg/" + VERSION
    protocol_version = "HTTP/1.1"

    # --- plumbing --------------------------------------------------------

    def log_message(self, fmt, *args):  # silence the default stderr logging
        pass

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        self._status = 0
        self._body_consumed = False
        path = urlparse(self.path).path
        try:
            self._route(method, path)
        except ApiError as e:
            self._send_json({"error": e.msg}, e.code)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            self._status = self._status or 499
        except Exception as e:  # never let one request kill the thread silently
            try:
                self._send_json({"error": "internal error: %s" % e}, 500)
            except Exception:
                self.close_connection = True
        finally:
            print("%s %s %s" % (method, path, self._status or "-"), flush=True)

    def _send_json(self, obj: Any, status: int = 200,
                   cookie: Optional[str] = None) -> None:
        if status >= 400:
            self._drain_or_close()
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)
        self._status = status

    def _drain_or_close(self) -> None:
        """Before an error response: consume a small unread request body so
        keep-alive stays usable, or mark the connection for close."""
        if self._body_consumed:
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if 0 < length <= CHUNK:
            remaining = length
            while remaining > 0:
                got = self.rfile.read(min(SEND_CHUNK, remaining))
                if not got:
                    break
                remaining -= len(got)
            self._body_consumed = True
        elif length > CHUNK:
            self.close_connection = True

    def _read_json_body(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad Content-Length")
        if length > MAX_JSON_BODY:
            raise ApiError(400, "body too large")
        raw = self.rfile.read(length) if length > 0 else b""
        self._body_consumed = True
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "invalid JSON body")
        if not isinstance(obj, dict):
            raise ApiError(400, "JSON body must be an object")
        return obj

    def _stream_body_to_file(self, dest: Path, max_bytes: int = 0,
                             allow_empty: bool = False, hasher: Any = None,
                             finalize: bool = True) -> int:
        """Stream the request body straight to dest via a .tmp file in 1 MB
        reads. Never holds the blob in memory. Returns the byte count.
        hasher (a hashlib object), when given, is fed every chunk as it
        streams - no extra read of the blob. With finalize=False the bytes
        stay in dest's .tmp file so the caller can dedupe-check the digest,
        then os.replace or unlink the tmp itself."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad Content-Length")
        if length <= 0 and not allow_empty:
            raise ApiError(400, "empty body")
        if max_bytes and length > max_bytes:
            raise ApiError(400, "body too large")
        tmp = dest.with_name(dest.name + ".tmp")
        remaining = length
        try:
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise ApiError(400, "truncated body")
                    f.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    remaining -= len(chunk)
        except ApiError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            self.close_connection = True
            raise
        self._body_consumed = True
        if finalize:
            os.replace(tmp, dest)
        return length

    def _send_file(self, path: Path, ctype: str) -> None:
        """Send a file, honoring a single 'bytes=a-b' Range header."""
        try:
            size = path.stat().st_size
        except OSError:
            raise ApiError(404, "not found")
        rng_header = self.headers.get("Range")
        rng = parse_range(rng_header, size) if rng_header else None
        if rng is not None:
            start, end = rng
            status, send_len = 206, end - start + 1
        else:
            start, end = 0, size - 1
            status, send_len = 200, size
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(send_len))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = send_len
            while remaining > 0:
                chunk = f.read(min(SEND_CHUNK, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        self._status = status

    def _query(self) -> Dict[str, str]:
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        return {k: v[0] for k, v in qs.items()}

    def _require_auth(self) -> None:
        if self._bearer_ok() or self._session_ok():
            return
        raise ApiError(401, "unauthorized")

    def _bearer_ok(self) -> bool:
        header = self.headers.get("Authorization") or ""
        expected = "Bearer " + TOKEN if TOKEN else None
        return expected is not None and hmac.compare_digest(header, expected)

    def _cookie_session_id(self) -> Optional[str]:
        header = self.headers.get("Cookie") or ""
        for part in header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE and value:
                return value
        return None

    def _session_ok(self) -> bool:
        """True when the request carries a live nd_session cookie. Refreshes
        the 90-day sliding expiry, but only persists the touch when lastSeen
        is over an hour old so cookie GETs stay cheap."""
        sid = self._cookie_session_id()
        if not sid:
            return False
        now = now_ms()
        with LOCK:
            sessions = load_sessions()
            sess = sessions.get(sid)
            if not isinstance(sess, dict):
                return False
            if session_expiry(sess) <= now:
                save_sessions(sessions)  # prune-on-write drops it
                return False
            try:
                last_seen = int(sess.get("lastSeen") or 0)
            except (TypeError, ValueError):
                last_seen = 0
            if now - last_seen >= SESSION_TOUCH_MS:
                sess["lastSeen"] = now
                sess["expiresAt"] = now + SESSION_TTL_MS
                save_sessions(sessions)
        return True

    # --- routing ---------------------------------------------------------

    ROUTES = []  # filled in below the class body: (method, regex, func name)

    # v1.3: reachable with no auth at all (logout stays behind the gate)
    OPEN_AUTH = {
        ("GET", "/api/auth/me"): "h_auth_me",
        ("POST", "/api/auth/setup"): "h_auth_setup",
        ("POST", "/api/auth/login"): "h_auth_login",
    }

    def _route(self, method: str, path: str) -> None:
        if method == "GET" and path == "/api/health":
            self._send_json({"ok": True, "version": VERSION, "time": now_ms()})
            return
        if path == "/api" or path.startswith("/api/"):
            open_auth = self.OPEN_AUTH.get((method, path))
            if open_auth is not None:
                getattr(self, open_auth)()
                return
            # v1.7: Document Server calls these two with a ticket in the path
            # and no session. The ticket is the authority (one file, one
            # purpose, expiring) and the callback also verifies the DS
            # signature, so the session gate is skipped here only.
            ticketed = ((method == "GET" and path.startswith("/api/office/dl/"))
                        or (method == "POST" and path.startswith("/api/office/cb/")))
            # v1.8: a share link is its own credential, so the two guest routes
            # run without a session. Both resolve only ACTIVE shares and are
            # scoped to the single file the share names.
            shared = (path.startswith("/api/share/")
                      and (method == "GET"
                           or (method == "POST" and path.endswith("/session"))))
            if not ticketed and not shared:
                self._require_auth()
            for m, rx, fname in self.ROUTES:
                if m != method:
                    continue
                match = rx.match(path)
                if match:
                    getattr(self, fname)(*[check_id(g) for g in match.groups()])
                    return
            raise ApiError(404, "no such endpoint: %s %s" % (method, path))
        if method == "GET":
            self._serve_static(path)
            return
        raise ApiError(405, "method not allowed")

    # --- static PWA ------------------------------------------------------

    def _serve_office(self, path: str) -> bool:
        """DAWG OFFICE editors. Returns False when the bundle is not deployed,
        so /office/ 404s honestly instead of falling back to the PWA shell."""
        if not OFFICE_DIR.is_dir():
            return False
        root = OFFICE_DIR.resolve()
        rel = unquote(path)[len("/office/"):].lstrip("/")
        candidate = (root / rel) if rel else (root / "index.html")
        try:
            resolved = candidate.resolve()
        except OSError:
            return False
        inside = (str(resolved) == str(root)
                  or str(resolved).startswith(str(root) + os.sep))
        if not inside or not resolved.is_file():
            return False
        ctype = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        self._send_file(resolved, ctype)
        return True

    def _serve_sdkjs(self, path: str) -> bool:
        """The editing engine, served from its own root at /sdkjs/."""
        if not SDKJS_DIR.is_dir():
            return False
        root = SDKJS_DIR.resolve()
        rel = unquote(path)[len("/sdkjs/"):].lstrip("/")
        if not rel:
            return False
        try:
            resolved = (root / rel).resolve()
        except OSError:
            return False
        inside = (str(resolved) == str(root)
                  or str(resolved).startswith(str(root) + os.sep))
        if not inside or not resolved.is_file():
            return False
        ctype = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        self._send_file(resolved, ctype)
        return True

    def _serve_static(self, path: str) -> None:
        if path.startswith("/sdkjs/"):
            if self._serve_sdkjs(path):
                return
            # never fall through to the SPA shell: the editor would receive
            # HTML where it expects JavaScript and fail with "Asc is not defined"
            raise ApiError(404, "sdkjs is not deployed on this server")
        if path.startswith("/office/") or path == "/office":
            if self._serve_office(path if path != "/office" else "/office/"):
                return
            raise ApiError(404, "DAWG OFFICE bundle is not deployed on this server")
        root = STATIC_DIR.resolve()
        rel = unquote(path).lstrip("/")
        candidate = (root / rel) if rel else (root / "index.html")
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = root / "index.html"
        inside = str(resolved) == str(root) or str(resolved).startswith(str(root) + os.sep)
        if not inside or not resolved.is_file():
            resolved = root / "index.html"  # SPA fallback for client routes
        if not resolved.is_file():
            raise ApiError(404, "not found (no static build at %s)" % root)
        ctype = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        self._send_file(resolved, ctype)

    # --- auth (v1.3) -------------------------------------------------------

    def _start_session(self, username: str) -> None:
        """Create + persist a session, then answer 200 with the cookie."""
        sid = secrets.token_urlsafe(32)
        now = now_ms()
        with LOCK:
            sessions = load_sessions()
            sessions[sid] = {"createdAt": now, "lastSeen": now,
                             "expiresAt": now + SESSION_TTL_MS}
            save_sessions(sessions)
        self._send_json({"ok": True, "username": username},
                        cookie=session_cookie(sid))

    def h_auth_me(self) -> None:
        """Login-status probe: open to everyone, never 401s. A garbage or
        expired cookie just reads as loggedIn false."""
        auth = load_auth()
        logged_in = self._bearer_ok() or self._session_ok()
        out = {"loggedIn": logged_in, "setupNeeded": auth is None}
        if logged_in and auth is not None:
            out["username"] = auth.get("username")
        self._send_json(out)

    def h_auth_setup(self) -> None:
        """One-time credential creation; 409 once auth.json exists (a corrupt
        auth.json also 409s rather than being silently overwritten)."""
        body = self._read_json_body()
        username = body.get("username")
        password = body.get("password")
        with LOCK:
            if load_auth() is not None or AUTH_FILE.exists():
                raise ApiError(409, "setup already completed")
            if not isinstance(username, str) or not (1 <= len(username) <= USERNAME_MAX):
                raise ApiError(400, "username must be 1-%d chars" % USERNAME_MAX)
            if not isinstance(password, str) or len(password) < PASSWORD_MIN:
                raise ApiError(400, "password must be at least %d chars" % PASSWORD_MIN)
            salt = secrets.token_bytes(SALT_BYTES)
            record = {
                "username": username,
                "salt": salt.hex(),
                "hash": hash_password(password, salt, PBKDF2_ITERATIONS),
                "iterations": PBKDF2_ITERATIONS,
            }
            AUTH_DIR.mkdir(parents=True, exist_ok=True)
            write_json_atomic(AUTH_FILE, record)
        self._start_session(username)

    def h_auth_login(self) -> None:
        body = self._read_json_body()
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            raise ApiError(400, "username and password (strings) required")
        auth = load_auth()
        if auth is None:
            raise ApiError(401, "invalid credentials")
        try:
            salt = bytes.fromhex(str(auth.get("salt") or ""))
            iterations = int(auth.get("iterations") or PBKDF2_ITERATIONS)
        except ValueError:
            raise ApiError(500, "corrupt auth store")
        derived = hash_password(password, salt, iterations)
        # both compares always run; & instead of `and` avoids a short circuit
        user_ok = hmac.compare_digest(
            username.encode("utf-8"),
            str(auth.get("username") or "").encode("utf-8"))
        pass_ok = hmac.compare_digest(derived, str(auth.get("hash") or ""))
        if not (user_ok & pass_ok):
            raise ApiError(401, "invalid credentials")
        self._start_session(username)

    def h_auth_logout(self) -> None:
        """Kill the presented session (if any) and expire the cookie. Reached
        through the normal auth gate, so a bearer token also gets here."""
        sid = self._cookie_session_id()
        if sid:
            with LOCK:
                sessions = load_sessions()
                sessions.pop(sid, None)
                save_sessions(sessions)
        self._send_json({"ok": True}, cookie=clear_session_cookie())

    # --- classes ---------------------------------------------------------

    def h_classes_list(self) -> None:
        self._send_json(load_classes())

    def h_class_settings(self, class_id: str) -> None:
        body = self._read_json_body()
        if not isinstance(body.get("recordingAllowed"), bool):
            raise ApiError(400, "recordingAllowed (bool) required")
        with LOCK:
            classes = load_classes()
            cls = find_class(classes, class_id)
            if cls is None:
                raise ApiError(404, "unknown class: %s" % class_id)
            if cls.get("lockedOff"):
                raise ApiError(403, "recording is locked off for this class")
            cls["recordingAllowed"] = body["recordingAllowed"]
            write_json_atomic(CLASSES_FILE, classes)
        self._send_json(cls)

    # --- notes -----------------------------------------------------------

    def h_notes_list(self, class_id: str) -> None:
        get_class_or_404(class_id)
        notes = []
        for p in NOTES_DIR.glob("*.json"):
            note = read_json(p)
            if isinstance(note, dict) and note.get("classId") == class_id:
                notes.append(note)
        notes.sort(key=lambda n: n.get("updatedAt", 0), reverse=True)
        self._send_json(notes)

    def h_note_create(self, class_id: str) -> None:
        get_class_or_404(class_id)
        body = self._read_json_body()
        title = str(body.get("title") or "Untitled")
        with LOCK:
            page = blank_page("")  # noteId patched below once the note id exists
            note = {
                "id": new_id(),
                "classId": class_id,
                "title": title,
                "pageIds": [page["id"]],
                "createdAt": now_ms(),
                "updatedAt": now_ms(),
            }
            page["noteId"] = note["id"]
            write_json_atomic(PAGES_DIR / (page["id"] + ".json"), page)
            write_json_atomic(NOTES_DIR / (note["id"] + ".json"), note)
        self._send_json(note)

    def h_note_get(self, note_id: str) -> None:
        self._send_json(load_note_or_404(note_id))

    def h_page_add(self, note_id: str) -> None:
        body = self._read_json_body()
        with LOCK:
            note = load_note_or_404(note_id)
            after = body.get("afterIndex")
            if after is None:
                after = len(note["pageIds"]) - 1
            if not isinstance(after, int):
                raise ApiError(400, "afterIndex must be an integer")
            background = body.get("background")
            if background is not None and not isinstance(background, dict):
                raise ApiError(400, "background must be an object")
            w = body.get("w", 612)
            h = body.get("h", 792)
            page = blank_page(note_id, w=w, h=h, background=background)
            idx = max(0, min(len(note["pageIds"]), after + 1))
            note["pageIds"].insert(idx, page["id"])
            write_json_atomic(PAGES_DIR / (page["id"] + ".json"), page)
            touch_note(note)
        self._send_json(page)

    # --- pages -----------------------------------------------------------

    def h_page_get(self, page_id: str) -> None:
        page = read_json(PAGES_DIR / (page_id + ".json"))
        if page is None:
            raise ApiError(404, "unknown page: %s" % page_id)
        self._send_json(page)

    def h_page_put(self, page_id: str) -> None:
        body = self._read_json_body()
        page_file = PAGES_DIR / (page_id + ".json")
        with LOCK:
            stored = read_json(page_file)
            if stored is None:
                raise ApiError(404, "unknown page: %s" % page_id)
            # keep the previous revision around before overwriting (LWW)
            copy_atomic(page_file, page_file.with_name(page_file.name + ".bak"))
            body["id"] = page_id
            body["noteId"] = stored.get("noteId")
            body["rev"] = int(stored.get("rev", 0)) + 1  # client rev is ignored
            body["updatedAt"] = now_ms()
            write_json_atomic(page_file, body)
            note = read_json(NOTES_DIR / (str(body["noteId"]) + ".json"))
            if isinstance(note, dict):
                touch_note(note)  # keeps the notes list sorted by real activity
        self._send_json(body)

    # --- docs ------------------------------------------------------------

    def h_docs_list(self, class_id: str) -> None:
        get_class_or_404(class_id)
        docs = []
        for p in DOCS_DIR.glob("*.json"):
            meta = read_json(p)
            if isinstance(meta, dict) and meta.get("classId") == class_id:
                docs.append(meta)
        docs.sort(key=lambda d: d.get("uploadedAt", 0), reverse=True)
        self._send_json(docs)

    def h_doc_upload(self, class_id: str) -> None:
        get_class_or_404(class_id)
        q = self._query()
        name = q.get("name") or "document.pdf"  # parse_qs already URL-decoded it
        try:
            pages = int(q.get("pages") or 0)
        except ValueError:
            raise ApiError(400, "pages must be an integer")
        doc_id = new_id()
        dest = DOCS_DIR / (doc_id + ".pdf")
        digest = hashlib.sha256()
        nbytes = self._stream_body_to_file(dest, hasher=digest, finalize=False)
        tmp = dest.with_name(dest.name + ".tmp")
        sha256 = digest.hexdigest()
        with LOCK:
            existing = find_doc_by_hash(class_id, sha256)
            if existing is not None:
                # idempotent upload: these bytes are already stored for this
                # class, so drop the tmp and hand back the existing DocMeta
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                self._send_json(existing)
                return
            os.replace(tmp, dest)
            meta = {
                "id": doc_id,
                "classId": class_id,
                "name": name,
                "pages": pages,
                "bytes": nbytes,
                "sha256": sha256,
                "uploadedAt": now_ms(),
            }
            write_json_atomic(DOCS_DIR / (doc_id + ".json"), meta)
        self._send_json(meta)

    def h_doc_pdf(self, doc_id: str) -> None:
        pdf = DOCS_DIR / (doc_id + ".pdf")
        if not pdf.is_file():
            raise ApiError(404, "unknown doc: %s" % doc_id)
        self._send_file(pdf, "application/pdf")

    def h_doc_delete(self, doc_id: str) -> None:
        """Remove a doc blob + meta (cleanup of pre-dedupe duplicates)."""
        meta_file = DOCS_DIR / (doc_id + ".json")
        if read_json(meta_file) is None:
            raise ApiError(404, "unknown doc: %s" % doc_id)
        with LOCK:
            for p in (DOCS_DIR / (doc_id + ".pdf"), meta_file):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    raise ApiError(500, "could not delete doc: %s" % e)
        self._send_json({"ok": True})

    def h_note_import(self, note_id: str) -> None:
        body = self._read_json_body()
        doc_id = body.get("docId")
        if not doc_id or not ID_RE.match(str(doc_id)):
            raise ApiError(400, "docId required")
        if read_json(DOCS_DIR / (str(doc_id) + ".json")) is None:
            raise ApiError(404, "unknown doc: %s" % doc_id)
        try:
            page_count = int(body.get("pageCount"))
        except (TypeError, ValueError):
            raise ApiError(400, "pageCount (int) required")
        if page_count <= 0:
            raise ApiError(400, "pageCount must be positive")
        sizes = body.get("pageSizes") or []
        with LOCK:
            note = load_note_or_404(note_id)
            new_ids = []
            for i in range(page_count):
                w, h = 612, 792
                if i < len(sizes) and isinstance(sizes[i], list) and len(sizes[i]) == 2:
                    w, h = sizes[i][0], sizes[i][1]
                page = blank_page(
                    note_id, w=w, h=h,
                    background={"type": "pdf", "docId": doc_id, "page": i + 1},
                )
                write_json_atomic(PAGES_DIR / (page["id"] + ".json"), page)
                note["pageIds"].append(page["id"])
                new_ids.append(page["id"])
            touch_note(note)
        self._send_json({"pageIds": new_ids})

    # --- recordings ------------------------------------------------------

    def h_recording_upload(self, note_id: str) -> None:
        q = self._query()
        class_id = q.get("classId") or ""
        if not ID_RE.match(class_id):
            raise ApiError(400, "classId required")
        cls = get_class_or_404(class_id)
        # server-enforced policy: never trust the client toggle alone
        if cls.get("lockedOff") or not cls.get("recordingAllowed"):
            raise ApiError(403, "recording is not allowed for this class")
        load_note_or_404(note_id)
        mime = q.get("mime") or "audio/mp4"
        source = q.get("source") or "ipad"
        if source not in ("ipad", "laptop"):
            raise ApiError(400, "source must be ipad or laptop")
        try:
            duration = float(q.get("durationSec") or 0)
            started = int(q.get("startedAt") or now_ms())
        except ValueError:
            raise ApiError(400, "bad durationSec or startedAt")
        rec_id = new_id()
        blob = AUDIO_DIR / (rec_id + "." + ext_for_mime(mime))
        self._stream_body_to_file(blob)
        meta = {
            "id": rec_id,
            "noteId": note_id,
            "classId": class_id,
            "startedAt": started,
            "durationSec": duration,
            "mime": mime,
            "source": source,
            "status": "uploaded",
            "transcriptFile": None,
            "styleNoteVaultPath": None,
        }
        write_json_atomic(AUDIO_DIR / (rec_id + ".json"), meta)
        self._send_json(meta)

    def h_note_recordings(self, note_id: str) -> None:
        """RecordingMeta[] for a note, oldest first - blobs are kept now
        (v1.2) so the client can offer tap-to-replay."""
        load_note_or_404(note_id)
        recs = []
        for p in AUDIO_DIR.glob("*.json"):
            meta = read_json(p)
            if isinstance(meta, dict) and meta.get("noteId") == note_id:
                recs.append(meta)
        recs.sort(key=lambda r: r.get("startedAt", 0))
        self._send_json(recs)

    def h_recording_get(self, rec_id: str) -> None:
        meta = load_rec_or_404(rec_id)
        blob = find_audio_blob(rec_id)
        if blob is None:
            raise ApiError(404, "recording blob deleted")
        self._send_file(blob, meta.get("mime") or "application/octet-stream")

    def h_worker_pending(self) -> None:
        recs = []
        for p in AUDIO_DIR.glob("*.json"):
            meta = read_json(p)
            if isinstance(meta, dict) and meta.get("status") == "uploaded":
                recs.append(meta)
        recs.sort(key=lambda r: r.get("startedAt", 0))
        docs = [d for d in (read_json(p) for p in DOCS_DIR.glob("*.json"))
                if isinstance(d, dict)]
        docs.sort(key=lambda d: d.get("uploadedAt", 0))
        self._send_json({"recordings": recs, "docs": docs})

    def h_transcript_post(self, rec_id: str) -> None:
        with LOCK:
            meta = load_rec_or_404(rec_id)
            txt = TRANSCRIPTS_DIR / (rec_id + ".txt")
            self._stream_body_to_file(txt, max_bytes=MAX_TRANSCRIPT, allow_empty=True)
            meta["status"] = "transcribed"
            meta["transcriptFile"] = "transcripts/%s.txt" % rec_id
            write_json_atomic(AUDIO_DIR / (rec_id + ".json"), meta)
        self._send_json({"ok": True})

    def h_recording_status(self, rec_id: str) -> None:
        body = self._read_json_body()
        status = body.get("status")
        if status not in RECORDING_STATUSES:
            raise ApiError(400, "status must be one of %s" % (RECORDING_STATUSES,))
        with LOCK:
            meta = load_rec_or_404(rec_id)
            meta["status"] = status
            if "styleNoteVaultPath" in body:
                path_val = body.get("styleNoteVaultPath")
                if path_val is not None and not isinstance(path_val, str):
                    raise ApiError(400, "styleNoteVaultPath must be a string or null")
                meta["styleNoteVaultPath"] = path_val
            write_json_atomic(AUDIO_DIR / (rec_id + ".json"), meta)
        self._send_json(meta)

    def h_recording_blob_delete(self, rec_id: str) -> None:
        load_rec_or_404(rec_id)  # meta JSON stays; only the blob goes
        blob = find_audio_blob(rec_id)
        if blob is not None:
            try:
                os.unlink(blob)
            except OSError as e:
                raise ApiError(500, "could not delete blob: %s" % e)
        self._send_json({"ok": True})

    # --- live lecture sessions (v1.4) ----------------------------------------

    def h_live_start(self) -> None:
        """POST /api/live/start {noteId, classId} -> {liveId}. Same policy
        gate as recording uploads: 403 when the class is lockedOff or its
        recordingAllowed toggle is off (server-enforced, never client trust)."""
        body = self._read_json_body()
        class_id = str(body.get("classId") or "")
        note_id = str(body.get("noteId") or "")
        if not ID_RE.match(class_id):
            raise ApiError(400, "classId required")
        if not ID_RE.match(note_id):
            raise ApiError(400, "noteId required")
        cls = get_class_or_404(class_id)
        if cls.get("lockedOff") or not cls.get("recordingAllowed"):
            raise ApiError(403, "recording is not allowed for this class")
        load_note_or_404(note_id)
        live_id = new_id()
        meta = {
            "liveId": live_id,
            "noteId": note_id,
            "classId": class_id,
            "startedAt": now_ms(),
            "status": "live",
            "lastSeq": 0,
            "consumedSeq": 0,
            "stoppedAt": None,
            "chunkMimes": {},
        }
        with LOCK:
            purge_stale_live_chunks()
            d = live_session_dir(live_id)
            d.mkdir(parents=True, exist_ok=True)
            write_json_atomic(d / "notes.json", {"notes": [], "transcriptTail": []})
            write_json_atomic(d / "meta.json", meta)
        self._send_json({"liveId": live_id})

    def h_live_chunk_upload(self, live_id: str) -> None:
        """POST /api/live/<liveId>/chunk?seq=N&mime=<m> raw audio ->
        {ok, lastSeq}. Each chunk is a complete standalone audio file,
        streamed straight to disk. Re-uploading a seq overwrites (retry-safe).
        409 once the session is stopped: late chunks would only be purged."""
        q = self._query()
        try:
            seq = int(q.get("seq") or "")
        except ValueError:
            raise ApiError(400, "seq (int) query param required")
        if seq < 1:
            raise ApiError(400, "seq must be >= 1")
        mime = q.get("mime") or "audio/mp4"
        meta = load_live_or_404(live_id)
        if meta.get("status") != "live":
            raise ApiError(409, "live session is stopped")
        dest = live_session_dir(live_id) / ("chunk-%d.%s" % (seq, ext_for_mime(mime)))
        self._stream_body_to_file(dest)
        with LOCK:
            purge_stale_live_chunks()
            meta = load_live_or_404(live_id)
            # a retried seq with a different mime must not leave a stale twin
            for p in live_session_dir(live_id).glob("chunk-%d.*" % seq):
                if p.name != dest.name and LIVE_CHUNK_RE.match(p.name):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
            meta["lastSeq"] = max(int(meta.get("lastSeq") or 0), seq)
            mimes = meta.get("chunkMimes")
            if not isinstance(mimes, dict):
                mimes = {}
            mimes[str(seq)] = mime
            meta["chunkMimes"] = mimes
            save_live_meta(meta)
        self._send_json({"ok": True, "lastSeq": meta["lastSeq"]})

    def h_live_state(self, live_id: str) -> None:
        """GET /api/live/<liveId>/state - what the Live view polls (~8s)."""
        meta = load_live_or_404(live_id)
        store = load_live_notes(live_id)
        self._send_json({
            "status": meta.get("status"),
            "lastSeq": meta.get("lastSeq", 0),
            "consumedSeq": meta.get("consumedSeq", 0),
            "notes": store["notes"],
            "transcriptTail": store["transcriptTail"],
        })

    def h_live_notes(self, live_id: str) -> None:
        """POST /api/live/<liveId>/notes {notes, transcriptTail, consumedSeq}
        -> meta. Notes are APPEND-ONLY and deduplicated by normalized text
        (lowercase, collapsed whitespace) within the session. Still accepted
        after stop so the worker can drain the final chunks."""
        body = self._read_json_body()
        raw_notes = body.get("notes")
        if raw_notes is None:
            raw_notes = []
        if not isinstance(raw_notes, list):
            raise ApiError(400, "notes must be a list")
        incoming = []
        for raw in raw_notes:
            if not isinstance(raw, dict):
                raise ApiError(400, "each note must be an object")
            t = raw.get("t")
            if not isinstance(t, str) or not MMSS_RE.match(t):
                raise ApiError(400, "note t must be 'MM:SS'")
            if raw.get("kind") not in LIVE_NOTE_KINDS:
                raise ApiError(400, "note kind must be one of %s" % (LIVE_NOTE_KINDS,))
            text = raw.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ApiError(400, "note text (nonempty string) required")
            incoming.append({"t": t, "kind": raw["kind"], "text": text.strip()})
        tail = body.get("transcriptTail")
        if tail is not None and (not isinstance(tail, list)
                                 or not all(isinstance(x, str) for x in tail)):
            raise ApiError(400, "transcriptTail must be a list of strings")
        consumed = body.get("consumedSeq")
        if consumed is not None and not isinstance(consumed, int):
            raise ApiError(400, "consumedSeq must be an integer")
        with LOCK:
            purge_stale_live_chunks()
            meta = load_live_or_404(live_id)
            store = load_live_notes(live_id)
            seen = set(normalize_live_text(str(n.get("text") or ""))
                       for n in store["notes"] if isinstance(n, dict))
            for note in incoming:
                key = normalize_live_text(note["text"])
                if key in seen:
                    continue
                seen.add(key)
                store["notes"].append(note)
            if tail is not None:
                store["transcriptTail"] = tail[-LIVE_TAIL_LINES:]
            write_json_atomic(live_session_dir(live_id) / "notes.json", store)
            if consumed is not None:
                # monotonic: a lagging worker POST never rolls progress back
                meta["consumedSeq"] = max(int(meta.get("consumedSeq") or 0),
                                          consumed)
                save_live_meta(meta)
        self._send_json(meta)

    def h_live_stop(self, live_id: str) -> None:
        """POST /api/live/<liveId>/stop -> meta. Idempotent: a second stop
        keeps the original stoppedAt (it anchors the 24h chunk purge)."""
        with LOCK:
            purge_stale_live_chunks()
            meta = load_live_or_404(live_id)
            if meta.get("status") != "stopped":
                meta["status"] = "stopped"
                meta["stoppedAt"] = now_ms()
                save_live_meta(meta)
        self._send_json(meta)

    def h_live_active(self) -> None:
        """GET /api/live/active -> LiveSession meta[] with status live
        (Library LIVE pill; any signed-in device can join a session)."""
        sessions = []
        if LIVE_DIR.is_dir():
            for d in LIVE_DIR.iterdir():
                if not d.is_dir():
                    continue
                meta = read_json(d / "meta.json")
                if isinstance(meta, dict) and meta.get("status") == "live":
                    sessions.append(meta)
        sessions.sort(key=lambda m: m.get("startedAt", 0))
        self._send_json(sessions)

    def h_live_chunks_list(self, live_id: str) -> None:
        """GET /api/live/<liveId>/chunks?after=N -> [{seq, mime}] sorted seq
        asc. Listed from the files actually on disk, so purged chunks vanish
        from the listing even though lastSeq in meta still remembers them."""
        meta = load_live_or_404(live_id)
        q = self._query()
        try:
            after = int(q.get("after") or 0)
        except ValueError:
            raise ApiError(400, "after must be an integer")
        out = []
        for p in live_session_dir(live_id).glob("chunk-*"):
            m = LIVE_CHUNK_RE.match(p.name)
            if not m:
                continue
            seq = int(m.group(1))
            if seq <= after:
                continue
            ext = p.suffix.lstrip(".")
            out.append({"seq": seq, "mime": live_chunk_mime(meta, seq, ext)})
        out.sort(key=lambda c: c["seq"])
        self._send_json(out)

    def h_live_chunk_get(self, live_id: str, seq_raw: str) -> None:
        """GET /api/live/<liveId>/chunk/<seq> -> audio bytes (worker pull)."""
        meta = load_live_or_404(live_id)
        seq = int(seq_raw)  # route regex guarantees digits
        blob = find_live_chunk(live_id, seq)
        if blob is None:
            raise ApiError(404, "unknown chunk: %d" % seq)
        self._send_file(blob, live_chunk_mime(meta, seq, blob.suffix.lstrip(".")))

    # --- schedule (v1.1) ---------------------------------------------------

    def h_schedule_now(self) -> None:
        """In-class when ET now falls within [start-20min, end] of a meeting
        block today; otherwise classId null + the next block within 12h today.
        Tie rule: when a pre-class window overlaps the previous class's tail,
        the later-starting block wins (that is the note Pat is about to take)."""
        now = eastern_now()
        current, upcoming = schedule_blocks(now)
        if current is not None:
            _, cls, meeting = current
            self._send_json({
                "classId": cls["id"],
                "className": cls.get("name") or "",
                "room": meeting.get("room"),
                "until": meeting.get("end"),
                "suggestedTitle": "%s lecture %s"
                                  % (class_code(cls.get("name") or ""),
                                     now.strftime("%Y-%m-%d")),
            })
            return
        nxt = None
        if upcoming:
            upcoming.sort(key=lambda t: t[0])
            _, cls, meeting = upcoming[0]
            nxt = {
                "classId": cls["id"],
                "className": cls.get("name") or "",
                "room": meeting.get("room"),
                "startsAt": meeting.get("start"),
            }
        self._send_json({"classId": None, "next": nxt})

    # --- agenda (v1.1) -----------------------------------------------------

    def h_agenda_list(self) -> None:
        q = self._query()
        frm = q.get("from")
        to = q.get("to")
        if frm is None or to is None:
            today = eastern_now().date()
            if frm is None:
                frm = today.strftime("%Y-%m-%d")
            if to is None:
                to = (today + datetime.timedelta(days=AGENDA_DEFAULT_DAYS)
                      ).strftime("%Y-%m-%d")
        for label, val in (("from", frm), ("to", to)):
            if not DATE_RE.match(val):
                raise ApiError(400, "%s must be YYYY-MM-DD" % label)
        items = [it for it in load_agenda().values()
                 if isinstance(it, dict) and frm <= (it.get("date") or "") <= to]
        # deterministic order: by day, timed items before all-day, then id
        items.sort(key=lambda it: ((it.get("date") or ""),
                                   (it.get("time") or "99:99"),
                                   (it.get("id") or "")))
        self._send_json(items)

    def h_agenda_bulk(self) -> None:
        body = self._read_json_body()
        items = body.get("items")
        if not isinstance(items, list):
            raise ApiError(400, "items (list) required")
        stamped = []
        for raw in items:
            if not isinstance(raw, dict):
                raise ApiError(400, "each item must be an object")
            item_id = str(raw.get("id") or "")
            if not ID_RE.match(item_id):
                raise ApiError(400, "item id required (letters/digits/-/_)")
            date = raw.get("date")
            if not isinstance(date, str) or not DATE_RE.match(date):
                raise ApiError(400, "item %s: date must be YYYY-MM-DD" % item_id)
            if raw.get("kind") not in AGENDA_KINDS:
                raise ApiError(400, "item %s: kind must be one of %s"
                                    % (item_id, (AGENDA_KINDS,)))
            if raw.get("source") not in AGENDA_SOURCES:
                raise ApiError(400, "item %s: source must be one of %s"
                                    % (item_id, (AGENDA_SOURCES,)))
            t = raw.get("time")
            if t is not None and (not isinstance(t, str) or not HHMM_RE.match(t)):
                raise ApiError(400, "item %s: time must be HH:MM or null" % item_id)
            item = dict(raw)
            item["id"] = item_id
            item["title"] = str(raw.get("title") or "")
            item["done"] = bool(raw.get("done", False))
            item["updatedAt"] = now_ms()  # server-stamped; client value ignored
            stamped.append(item)
        with LOCK:
            agenda = load_agenda()
            for item in stamped:
                agenda[item["id"]] = item  # upsert REPLACES the stored item
            write_json_atomic(AGENDA_FILE, agenda)
        self._send_json({"upserted": len(stamped)})

    def h_agenda_done(self, item_id: str) -> None:
        body = self._read_json_body()
        if not isinstance(body.get("done"), bool):
            raise ApiError(400, "done (bool) required")
        with LOCK:
            agenda = load_agenda()
            item = agenda.get(item_id)
            if not isinstance(item, dict):
                raise ApiError(404, "unknown agenda item: %s" % item_id)
            item["done"] = body["done"]
            item["updatedAt"] = now_ms()
            write_json_atomic(AGENDA_FILE, agenda)
        self._send_json(item)

    # --- new-note title suggestions (v1.5) -----------------------------------

    def h_suggest_events_post(self) -> None:
        """Wholesale-replace the upcoming personal-calendar events used by the
        title suggester. Populated by the worker skill from Google Calendar;
        this server never talks to Google itself."""
        body = self._read_json_body()
        raw = body.get("events")
        if not isinstance(raw, list):
            raise ApiError(400, "events (list) required")
        cleaned = []
        for ev in raw[:SUGGEST_EVENTS_CAP]:
            if not isinstance(ev, dict):
                continue
            title = str(ev.get("title") or "").strip()
            start = ev.get("start")
            if not title or not isinstance(start, (int, float)):
                continue
            end = ev.get("end")
            cleaned.append({
                "title": title[:300],
                "start": int(start),
                "end": int(end) if isinstance(end, (int, float)) else None,
            })
        with LOCK:
            write_json_atomic(SUGGEST_FILE,
                              {"events": cleaned, "updatedAt": now_ms()})
        self._send_json({"ok": True, "count": len(cleaned)})

    def h_suggest_titles(self) -> None:
        """Ranked New-note title chips: live class block, imminent calendar
        events, due agenda items (requested class first), then the next class
        block today. Max 6, deduped by title."""
        pref_class = self._query().get("classId")
        now = eastern_now()
        now_min = now.hour * 60 + now.minute
        now_epoch_ms = now_ms()
        today_str = now.strftime("%Y-%m-%d")
        suggestions = []
        seen = set()
        sched_codes = []

        def add(title, source, class_id, reason):
            key = title.casefold()
            if key in seen or len(suggestions) >= SUGGEST_MAX:
                return
            seen.add(key)
            suggestions.append({"title": title, "source": source,
                                "classId": class_id, "reason": reason})

        current, upcoming = schedule_blocks(now)

        # 1. live (or about-to-start) class meeting block
        if current is not None:
            start_min, cls, _meeting = current
            code = class_code(cls.get("name") or "")
            sched_codes.append(code.casefold())
            reason = ("in class now" if now_min >= start_min
                      else "class starts soon")
            add("%s lecture %s" % (code, today_str),
                "schedule", cls["id"], reason)

        # 2. personal calendar events running now or starting within 2 hours
        stored = read_json(SUGGEST_FILE) or {}
        events = stored.get("events") or []
        if isinstance(events, list):
            for ev in sorted(events,
                             key=lambda e: e.get("start") or 0):
                if not isinstance(ev, dict):
                    continue
                title = str(ev.get("title") or "").strip()
                start = ev.get("start")
                if not title or not isinstance(start, (int, float)):
                    continue
                end = ev.get("end")
                running = (start <= now_epoch_ms
                           and isinstance(end, (int, float))
                           and now_epoch_ms <= end)
                soon = 0 <= start - now_epoch_ms <= 2 * 3600 * 1000
                if not (running or soon):
                    continue
                low = title.casefold()
                if any(code and code in low for code in sched_codes):
                    continue  # the class meeting itself is already tier 1
                start_dt = datetime.datetime.fromtimestamp(
                    start / 1000, tz=eastern_tz())
                reason = ("happening now" if running
                          else "starts %s" % start_dt.strftime("%I:%M %p").lstrip("0"))
                add("%s - %s" % (title, today_str), "gcal", None, reason)

        # 3. agenda items due within 7 days (requested class floats first)
        horizon = (now.date() + datetime.timedelta(days=7)).strftime("%Y-%m-%d")
        due = [it for it in load_agenda().values()
               if isinstance(it, dict)
               and not it.get("done")
               and today_str <= (it.get("date") or "") <= horizon]
        due.sort(key=lambda it: (0 if pref_class and it.get("classId") == pref_class else 1,
                                 it.get("date") or "",
                                 it.get("time") or "99:99"))
        for it in due:
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            suffix = "review" if it.get("kind") in ("exam", "quiz") else "notes"
            date_s = it.get("date") or ""
            if date_s == today_str:
                reason = "due today"
            elif date_s == (now.date() + datetime.timedelta(days=1)).strftime("%Y-%m-%d"):
                reason = "due tomorrow"
            else:
                try:
                    reason = "due %s" % datetime.datetime.strptime(
                        date_s, "%Y-%m-%d").strftime("%a")
                except ValueError:
                    reason = "due soon"
            add("%s %s" % (title, suffix), "agenda", it.get("classId"), reason)

        # 4. next class block today
        if upcoming:
            upcoming.sort(key=lambda t: t[0])
            start_min, cls, meeting = upcoming[0]
            code = class_code(cls.get("name") or "")
            start_12h = "%d:%02d %s" % ((start_min // 60 - 1) % 12 + 1,
                                        start_min % 60,
                                        "AM" if start_min < 720 else "PM")
            add("%s lecture %s" % (code, today_str), "schedule", cls["id"],
                "starts %s" % start_12h)

        self._send_json({"suggestions": suggestions})


    # --- class files + desktop editing (v1.6) --------------------------------

    def h_files_list(self, class_id):
        get_class_or_404(class_id)
        out = []
        for p in FILES_DIR.glob("*.json"):
            meta = read_json(p)
            if isinstance(meta, dict) and meta.get("classId") == class_id:
                out.append(meta)
        out.sort(key=lambda m: m.get("updatedAt") or 0, reverse=True)
        self._send_json(out)

    def h_file_upload(self, class_id):
        get_class_or_404(class_id)
        name = (self._query().get("name") or "").strip() or "document.docx"
        name = os.path.basename(name)[:200]
        ext = os.path.splitext(name)[1].lower().lstrip(".")
        if ext not in FILE_EXTS:
            raise ApiError(400, "unsupported file type: .%s" % ext)
        file_id = new_id()
        dest = FILES_DIR / ("%s-v1.%s" % (file_id, ext))
        nbytes = self._stream_body_to_file(dest)
        now = now_ms()
        meta = {
            "id": file_id, "classId": class_id, "name": name, "ext": ext,
            "version": 1, "size": nbytes, "createdAt": now, "updatedAt": now,
            "hasPreview": False,
            "edit": {"status": "idle", "requestedAt": None, "message": None},
        }
        with LOCK:
            write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
        self._send_json(meta)

    def h_file_get(self, file_id):
        meta = load_file_or_404(file_id)
        raw = self._query().get("version")
        version = meta["version"]
        if raw is not None:
            try:
                version = int(raw)
            except ValueError:
                raise ApiError(400, "version must be an integer")
        blob = FILES_DIR / ("%s-v%d.%s" % (file_id, version, meta["ext"]))
        if not blob.exists():
            raise ApiError(404, "no version %s of this file" % version)
        self._send_file(blob, file_mime(meta["ext"]))

    def h_file_version_post(self, file_id):
        meta = load_file_or_404(file_id)
        version = int(meta["version"]) + 1
        dest = FILES_DIR / ("%s-v%d.%s" % (file_id, version, meta["ext"]))
        nbytes = self._stream_body_to_file(dest)
        with LOCK:
            meta = load_file_or_404(file_id)
            meta["version"] = version
            meta["size"] = nbytes
            meta["updatedAt"] = now_ms()
            meta["hasPreview"] = False
            write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
        self._send_json(meta)

    def h_file_delete(self, file_id):
        load_file_or_404(file_id)
        with LOCK:
            for path in FILES_DIR.glob(file_id + "*"):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        self._send_json({"ok": True})

    def h_file_preview_get(self, file_id):
        meta = load_file_or_404(file_id)
        pdf = FILES_DIR / (file_id + "-preview.pdf")
        if not meta.get("hasPreview") or not pdf.exists():
            raise ApiError(404, "no preview for this file yet")
        self._send_file(pdf, "application/pdf")

    def h_file_preview_post(self, file_id):
        load_file_or_404(file_id)
        dest = FILES_DIR / (file_id + "-preview.pdf")
        self._stream_body_to_file(dest)
        with LOCK:
            meta = load_file_or_404(file_id)
            meta["hasPreview"] = True
            write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
        self._send_json(meta)

    def h_file_edit_request(self, file_id):
        with LOCK:
            meta = load_file_or_404(file_id)
            edit = meta.get("edit") or {}
            if edit.get("status") in ("requested", "opened"):
                raise ApiError(409, "this file is already open for editing")
            meta["edit"] = {"status": "requested", "requestedAt": now_ms(),
                            "message": None}
            write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
        self._send_json(meta)

    def h_file_edit_requests(self):
        out = []
        for p in FILES_DIR.glob("*.json"):
            meta = read_json(p)
            if (isinstance(meta, dict)
                    and (meta.get("edit") or {}).get("status") == "requested"):
                out.append(meta)
        out.sort(key=lambda m: (m.get("edit") or {}).get("requestedAt") or 0)
        self._send_json(out)

    def h_file_edit_status(self, file_id):
        body = self._read_json_body()
        status = body.get("status")
        if status not in ("idle", "requested", "opened", "saved", "failed"):
            raise ApiError(400, "status must be idle|requested|opened|saved|failed")
        message = body.get("message")
        with LOCK:
            meta = load_file_or_404(file_id)
            edit = meta.get("edit") or {}
            edit["status"] = status
            edit["message"] = str(message)[:300] if message else None
            if status == "requested":
                edit["requestedAt"] = now_ms()
            meta["edit"] = edit
            write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
        self._send_json(meta)


    # --- DAWG OFFICE bridge (v1.7) ------------------------------------------

    def h_office_session(self, file_id):
        """Signed DocEditor config for the owner. Auth required."""
        meta = load_file_or_404(file_id)
        office_secret()   # fail early and clearly when DS is not configured
        ticket = mint_office_ticket(file_id)
        config = office_config_for(meta, ticket, can_edit=True,
                                   user_id=OWNER_USER_ID,
                                   user_name=owner_display_name())
        self._send_json({"config": config, "dsUrl": OFFICE_DS_PUBLIC,
                         "file": meta})

    # --- sharing (v1.8) -----------------------------------------------------

    def h_share_create(self, file_id):
        meta = load_file_or_404(file_id)
        body = self._read_json_body()
        mode = body.get("mode") or "view"
        if mode not in ("view", "edit"):
            raise ApiError(400, "mode must be view or edit")
        try:
            days = int(body.get("days") or SHARE_DEFAULT_DAYS)
        except (TypeError, ValueError):
            raise ApiError(400, "days must be a number")
        if days < 1 or days > SHARE_MAX_DAYS:
            raise ApiError(400, "days must be between 1 and %d" % SHARE_MAX_DAYS)
        label = str(body.get("label") or "").strip()[:80] or None
        share_id = secrets.token_urlsafe(24)
        now = now_ms()
        share = {
            "shareId": share_id, "fileId": file_id,
            "classId": meta.get("classId"), "mode": mode, "label": label,
            "createdAt": now, "expiresAt": now + days * 86400000,
            "revokedAt": None, "lastUsedAt": None, "uses": 0,
        }
        with LOCK:
            shares = load_shares()
            shares[share_id] = share
            write_json_atomic(SHARES_FILE, shares)
        self._send_json(share)

    def h_share_list(self, file_id):
        load_file_or_404(file_id)
        out = []
        for share in load_shares().values():
            if isinstance(share, dict) and share.get("fileId") == file_id:
                row = dict(share)
                row["state"] = share_state(share)
                out.append(row)
        out.sort(key=lambda s: (s["state"] != "active",
                                -(s.get("createdAt") or 0)))
        self._send_json(out)

    def h_share_revoke(self, share_id):
        with LOCK:
            shares = load_shares()
            share = shares.get(share_id)
            if not isinstance(share, dict):
                raise ApiError(404, "unknown share")
            if not share.get("revokedAt"):
                share["revokedAt"] = now_ms()
                write_json_atomic(SHARES_FILE, shares)
        share = dict(share)
        share["state"] = share_state(share)
        self._send_json(share)

    def h_share_info(self, share_id):
        """Guest landing data. No auth: the link is the credential."""
        share = share_or_404(share_id)
        meta = load_file_or_404(share["fileId"])
        self._send_json({
            "file": {"name": meta.get("name"), "ext": meta.get("ext"),
                     "version": meta.get("version")},
            "mode": share["mode"],
            "expiresAt": share["expiresAt"],
            "label": share.get("label"),
        })

    def h_share_session(self, share_id):
        """Guest editor session. Coauthoring comes free: the document key is
        the same one the owner uses, so Document Server pairs the sessions."""
        share = share_or_404(share_id)
        meta = load_file_or_404(share["fileId"])
        office_secret()
        body = self._read_json_body()
        guest_name = str((body or {}).get("guestName") or "").strip()[:40]
        guest_id = str((body or {}).get("guestId") or "").strip()[:64]
        if not guest_id or not re.match(r"^[A-Za-z0-9_-]{4,64}$", guest_id):
            guest_id = "guest-" + secrets.token_urlsafe(8)
        can_edit = share["mode"] == "edit"
        ticket = mint_office_ticket(share["fileId"])
        config = office_config_for(meta, ticket, can_edit=can_edit,
                                   user_id=guest_id,
                                   user_name=guest_name or "Guest")
        touch_share(share_id)
        self._send_json({"config": config, "dsUrl": OFFICE_DS_PUBLIC,
                         "mode": share["mode"],
                         "file": {"name": meta.get("name"),
                                  "version": meta.get("version")}})

    def h_office_download(self, ticket):
        """Document Server fetching the file. The ticket is the authority:
        one file, single purpose, expiring."""
        entry = office_ticket_or_404(ticket)
        meta = load_file_or_404(entry["fileId"])
        blob = FILES_DIR / ("%s-v%d.%s" % (meta["id"], int(meta["version"]),
                                           meta["ext"]))
        if not blob.exists():
            raise ApiError(404, "file content is missing")
        self._send_file(blob, file_mime(meta["ext"]))

    def h_office_callback(self, ticket):
        """Document Server reporting on an editing session. Status 2 and 6
        carry a URL to the saved document, which becomes a new version."""
        entry = office_ticket_or_404(ticket)
        body = self._read_json_body()
        secret = office_secret()
        # When JWT is on, Document Server signs the callback body. Verify it,
        # so a ticket alone cannot be used to inject content.
        # The ticket travels to the browser inside the editor config, so it
        # cannot be the only authority on a write path. Document Server always
        # signs callbacks while JWT is enabled, so the signature is required.
        token = body.get("token")
        if not token:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        if not token:
            raise ApiError(403, "callback must be signed by Document Server")
        payload = jwt_verify(token, secret)
        if payload is None:
            raise ApiError(403, "callback signature is not valid")
        inner = payload.get("payload") if isinstance(payload, dict) else None
        body = inner if isinstance(inner, dict) else payload
        status = body.get("status")

        # Record liveness for EVERY status, after verification and before the
        # save branch. Wrapped so a bookkeeping failure can never stop DS from
        # allowing edits.
        try:
            with LOCK:
                m = load_file_or_404(entry["fileId"])
                office_note_liveness(m, body)
                write_json_atomic(FILES_DIR / (entry["fileId"] + ".json"), m)
        except Exception as e:      # noqa: BLE001
            print("office liveness skipped: %s" % e, flush=True)

        if status in (2, 6):
            url = body.get("url")
            if not url:
                raise ApiError(400, "save callback carried no url")
            # Document Server names itself in the save URL using a hostname
            # that only resolves INSIDE its container, so fetching it verbatim
            # failed with "nodename nor servname provided" and every save was
            # silently lost (the callback returns error 1 and DS moves on).
            #
            # Rewrite the host to the address we can actually reach, keeping
            # the path and query. This is also strictly safer than trusting the
            # callback's host: the path is authenticated by the JWT, but the
            # host was not, so fetching it verbatim let a forged-but-signed
            # callback point this server at any address it liked.
            parts = urllib.parse.urlsplit(url)
            internal = urllib.parse.urlsplit(OFFICE_DS_INTERNAL)
            fetch_url = urllib.parse.urlunsplit((
                internal.scheme, internal.netloc,
                parts.path, parts.query, "",
            ))
            if fetch_url != url:
                print("office: save url host %s -> %s"
                      % (parts.netloc, internal.netloc), flush=True)
            try:
                with urllib.request.urlopen(fetch_url, timeout=120) as resp:
                    content = resp.read()
            except Exception as e:
                print("office callback download failed: %s" % e, flush=True)
                self._send_json({"error": 1})
                return
            file_id = entry["fileId"]
            with LOCK:
                meta = load_file_or_404(file_id)
                version = int(meta["version"]) + 1
                dest = FILES_DIR / ("%s-v%d.%s" % (file_id, version, meta["ext"]))
                tmp = dest.with_name(dest.name + ".tmp")
                with io.open(tmp, "wb") as f:
                    f.write(content)
                os.replace(tmp, dest)
                meta["version"] = version
                meta["size"] = len(content)
                meta["updatedAt"] = now_ms()
                meta["hasPreview"] = False   # the render is stale now
                edit = meta.get("edit") or {}
                edit["status"] = "saved"
                edit["message"] = "saved as v%d from DAWG OFFICE" % version
                meta["edit"] = edit
                write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
            print("office: %s saved as v%d" % (file_id[:8], version), flush=True)
        self._send_json({"error": 0})


    # --- feedback (v1.9) ----------------------------------------------------

    def h_feedback_create(self):
        """One tap from anywhere in the app. Context comes from the client so
        Pat never has to explain where he was when it annoyed him."""
        body = self._read_json_body()
        text = str(body.get("text") or "").strip()
        if not text:
            raise ApiError(400, "feedback text is required")
        kind = body.get("kind") or "bug"
        if kind not in FEEDBACK_KINDS:
            kind = "bug"
        ctx_in = body.get("context")
        ctx = {}
        if isinstance(ctx_in, dict):
            for key in ("view", "classId", "noteId", "path", "appVersion",
                        "online", "screen"):
                val = ctx_in.get(key)
                if isinstance(val, bool) or val is None:
                    ctx[key] = val
                else:
                    ctx[key] = str(val)[:200]
        item = {
            "id": new_id(),
            "at": now_ms(),
            "kind": kind,
            "text": text[:FEEDBACK_MAX_TEXT],
            "context": ctx,
            "status": "new",
            "triageNote": None,
            "triagedAt": None,
        }
        with LOCK:
            items = load_feedback()
            items[item["id"]] = item
            write_json_atomic(FEEDBACK_FILE, items)
        print("feedback: %s - %s" % (kind, item["text"][:70]), flush=True)
        self._send_json(item)

    def h_feedback_list(self):
        want = self._query().get("status")
        out = [it for it in load_feedback().values()
               if isinstance(it, dict) and (not want or it.get("status") == want)]
        out.sort(key=lambda it: it.get("at") or 0, reverse=True)
        self._send_json(out)

    def h_feedback_status(self, item_id):
        body = self._read_json_body()
        status = body.get("status")
        if status not in ("new", "triaged", "done"):
            raise ApiError(400, "status must be new, triaged or done")
        note = body.get("triageNote")
        with LOCK:
            items = load_feedback()
            item = items.get(item_id)
            if not isinstance(item, dict):
                raise ApiError(404, "unknown feedback item")
            item["status"] = status
            item["triagedAt"] = now_ms()
            if note is not None:
                item["triageNote"] = str(note)[:500]
            write_json_atomic(FEEDBACK_FILE, items)
        self._send_json(item)


    # --- scratchpads + materials (v1.10) ------------------------------------

    def h_note_scratchpad(self, note_id, kind):
        """Get-or-create this note's scratchpad. Idempotent by design: the
        client asks on every mount and must always get the same document."""
        if kind not in SCRATCHPAD_KINDS:
            raise ApiError(404, "unknown scratchpad: %s" % kind)
        note = load_note_or_404(note_id)
        if kind == "shared":
            # The shared pad exists for PUP. Where PUP is barred it must not
            # exist at all, which turns the pane's label into enforcement.
            require_pup(str(note.get("classId") or ""))
        with LOCK:
            existing = find_scratchpad(note_id, kind)
            if existing:
                self._send_json(existing)
                return
            title = note.get("title") or "Untitled note"
            if kind == "shared":
                name = "%s - shared with PUP.docx" % title[:120]
                first = ("Shared with PUP. Anything PUP contributes appears here, "
                         "attributed, and you can edit or delete any of it. Your own "
                         "scratchpad stays private.")
            else:
                name = "%s - scratchpad.docx" % title[:120]
                first = ""
            file_id = new_id()
            blob = blank_docx_bytes(first)
            dest = FILES_DIR / ("%s-v1.docx" % file_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob)
            now = now_ms()
            meta = {
                "id": file_id,
                "classId": note.get("classId"),
                "noteId": note_id,
                "scratchpad": kind,
                "name": os.path.basename(name),
                "ext": "docx",
                "version": 1,
                "size": len(blob),
                "createdAt": now,
                "updatedAt": now,
                "hasPreview": False,
                "edit": {"status": "idle", "requestedAt": None, "message": None},
            }
            write_json_atomic(FILES_DIR / (file_id + ".json"), meta)
        print("scratchpad: created %s for note %s" % (kind, note_id[:8]), flush=True)
        self._send_json(meta)

    def h_note_materials(self, note_id):
        """Everything tied to this note's class, for the drill-down panel.

        Grouped rather than flat so the client can label the sections without
        re-deriving what each item is. PUP reads this too: Pat confirmed on
        2026-09-01 that it may see Canvas and the course materials, not only
        what it hears in the room.
        """
        note = load_note_or_404(note_id)
        class_id = note.get("classId")

        decks = []
        for path in DOCS_DIR.glob("*.json"):
            meta = read_json(path)
            if isinstance(meta, dict) and meta.get("classId") == class_id:
                decks.append({
                    "id": meta.get("id"), "name": meta.get("name"),
                    "kind": "deck", "uploadedAt": meta.get("uploadedAt") or 0,
                })
        decks.sort(key=lambda d: d.get("uploadedAt") or 0, reverse=True)

        files = []
        for path in FILES_DIR.glob("*.json"):
            meta = read_json(path)
            if (isinstance(meta, dict) and meta.get("classId") == class_id
                    and not meta.get("scratchpad")):
                files.append({
                    "id": meta.get("id"), "name": meta.get("name"),
                    "kind": "file", "ext": meta.get("ext"),
                    "updatedAt": meta.get("updatedAt") or 0,
                })
        files.sort(key=lambda f: f.get("updatedAt") or 0, reverse=True)

        notes = []
        for path in NOTES_DIR.glob("*.json"):
            meta = read_json(path)
            if (isinstance(meta, dict) and meta.get("classId") == class_id
                    and meta.get("id") != note_id):
                notes.append({
                    "id": meta.get("id"), "name": meta.get("title"),
                    "kind": "note", "updatedAt": meta.get("updatedAt") or 0,
                })
        notes.sort(key=lambda n: n.get("updatedAt") or 0, reverse=True)
        notes = notes[:25]

        canvas = []
        for item in load_agenda().values():
            if isinstance(item, dict) and item.get("classId") == class_id:
                canvas.append({
                    "id": item.get("id"), "name": item.get("title"),
                    "kind": "canvas", "url": item.get("url"),
                    "date": item.get("date"), "done": bool(item.get("done")),
                })
        canvas.sort(key=lambda c: c.get("date") or "", reverse=True)
        canvas = canvas[:25]

        self._send_json({
            "noteId": note_id,
            "classId": class_id,
            "groups": [
                {"key": "decks", "label": "Lecture slides", "items": decks},
                {"key": "files", "label": "Documents", "items": files},
                {"key": "canvas", "label": "Canvas", "items": canvas},
                {"key": "notes", "label": "My other notes", "items": notes},
            ],
        })


    # --- PUP (v1.12) --------------------------------------------------------

    def h_pup_state(self, class_id):
        """So the UI can say WHY PUP is unavailable instead of hiding it."""
        self._send_json(pup_state_for_class(class_id))

    def h_pup_post(self, note_id):
        """The worker posts proposals. Policy is enforced here, not in the UI:
        for a barred class this is a 403 and no proposal can exist at all."""
        require_pup_for_note(note_id)
        body = self._read_json_body()
        items = body.get("proposals")
        if not isinstance(items, list):
            raise ApiError(400, "proposals (list) required")
        note = load_note_or_404(note_id)
        made = []
        with LOCK:
            store = load_pup()
            for raw in items[:20]:
                if not isinstance(raw, dict):
                    continue
                text = str(raw.get("text") or "").strip()
                if not text:
                    continue
                kind = raw.get("kind")
                if kind not in PUP_KINDS:
                    kind = "connection"
                item = {
                    "id": new_id(),
                    "noteId": note_id,
                    "classId": note.get("classId"),
                    "at": now_ms(),
                    "kind": kind,
                    "text": text[:PUP_MAX_TEXT],
                    # The quote that triggered it, so Pat can check PUP rather
                    # than trust it. A proposal with no basis is an opinion.
                    "basis": str(raw.get("basis") or "")[:400] or None,
                    "t": str(raw.get("t") or "")[:12] or None,
                    "confidence": raw.get("confidence")
                    if raw.get("confidence") in ("high", "medium", "low") else "medium",
                    "status": "new",
                }
                store[item["id"]] = item
                made.append(item)
            if made:
                write_json_atomic(PUP_FILE, store)
        print("pup: %d proposal(s) for note %s" % (len(made), note_id[:8]), flush=True)
        self._send_json({"created": made})

    def h_pup_list(self, note_id):
        want = self._query().get("status")
        out = [i for i in load_pup().values()
               if isinstance(i, dict) and i.get("noteId") == note_id
               and (not want or i.get("status") == want)]
        out.sort(key=lambda i: i.get("at") or 0, reverse=True)
        self._send_json(out)

    def h_pup_status(self, item_id):
        body = self._read_json_body()
        status = body.get("status")
        if status not in ("new", "kept", "dismissed"):
            raise ApiError(400, "status must be new, kept or dismissed")
        with LOCK:
            store = load_pup()
            item = store.get(item_id)
            if not isinstance(item, dict):
                raise ApiError(404, "unknown proposal")
            item["status"] = status
            item["actedAt"] = now_ms()
            write_json_atomic(PUP_FILE, store)

        # Keeping a proposal is what sends it into the shared pad. A queued
        # item is retried by the worker when the document is next closed, so a
        # Keep during an open editing session is remembered, not lost.
        if status == "kept":
            try:
                res = pup_append_to_shared(item["noteId"], item["text"])
                item["written"] = res
                item["queued"] = False
            except ApiError as e:
                # ApiError carries .code/.msg, not .status/.message. Either way
                # the answer is the same: keep it queued and retry later, so a
                # Keep is never silently lost.
                item["queued"] = True
                if e.code != 409:
                    print("pup append deferred: %s" % e.msg, flush=True)
            with LOCK:
                store = load_pup()
                if item["id"] in store:
                    store[item["id"]].update({
                        "written": item.get("written"),
                        "queued": item.get("queued", False),
                    })
                    write_json_atomic(PUP_FILE, store)
        self._send_json(item)

    def h_office_state(self, file_id):
        """Is this document safe for an agent to touch right now?"""
        meta = load_file_or_404(file_id)
        state = office_state(meta)
        self._send_json({
            "fileId": file_id,
            "state": state,
            "safeToAppend": state == "closed",
            "office": office_block(meta),
        })


    def h_pup_flush(self, note_id):
        """Write every kept-but-queued proposal into the shared pad.

        Called by the worker once the document reads as closed. Ordered oldest
        first so the pad reads in the order the lecture happened.
        """
        require_pup_for_note(note_id)
        pending = [i for i in load_pup().values()
                   if isinstance(i, dict) and i.get("noteId") == note_id
                   and i.get("status") == "kept" and i.get("queued")]
        pending.sort(key=lambda i: i.get("at") or 0)
        written = []
        for item in pending:
            try:
                res = pup_append_to_shared(note_id, item["text"])
            except ApiError as e:
                # 409 means it reopened; stop and leave the rest queued rather
                # than hammering a document someone just started editing.
                self._send_json({"written": written, "stopped": e.msg})
                return
            written.append(item["id"])
            with LOCK:
                store = load_pup()
                if item["id"] in store:
                    store[item["id"]]["queued"] = False
                    store[item["id"]]["written"] = res
                    write_json_atomic(PUP_FILE, store)
        self._send_json({"written": written, "stopped": None})


    # --- live shared notes (v1.14) -----------------------------------------

    def h_shared_get(self, note_id):
        load_note_or_404(note_id)
        self._send_json(load_shared(note_id))

    def h_shared_patch(self, note_id):
        """Apply block operations. Used by PUP and by Pat's editor alike.

        ops: [{op: "append"|"update"|"remove"|"clear", ...}]

        PUP may only touch blocks it wrote. Pat may touch anything, including
        PUP's, because it is his document. That asymmetry is the whole point:
        an assistant that can delete your notes is not an assistant.
        """
        note = load_note_or_404(note_id)
        body = self._read_json_body()
        by = body.get("by")
        if by not in ("pup", "pat"):
            raise ApiError(400, "by must be pup or pat")
        if by == "pup":
            require_pup(str(note.get("classId") or ""))
        ops = body.get("ops")
        if not isinstance(ops, list):
            raise ApiError(400, "ops (list) required")

        with LOCK:
            doc = load_shared(note_id)
            blocks = doc["blocks"]
            index = {b.get("id"): b for b in blocks if isinstance(b, dict)}
            for op in ops[:100]:
                if not isinstance(op, dict):
                    continue
                kind_of = op.get("op")
                if kind_of == "clear" and by == "pup":
                    # "It can start over": PUP may drop everything IT wrote,
                    # and nothing of Pat's.
                    blocks = [b for b in blocks if b.get("by") != "pup"]
                    doc["blocks"] = blocks
                    index = {b.get("id"): b for b in blocks}
                    continue
                if kind_of == "append":
                    text = str(op.get("text") or "").strip()
                    if not text:
                        continue
                    k = op.get("kind")
                    blk = {
                        "id": new_id(),
                        "by": by,
                        "kind": k if k in SHARED_BLOCK_KINDS else "note",
                        "text": text[:2000],
                        "at": now_ms(),
                        "t": str(op.get("t") or "")[:12] or None,
                        "basis": str(op.get("basis") or "")[:400] or None,
                    }
                    blocks.append(blk)
                    index[blk["id"]] = blk
                elif kind_of in ("update", "remove"):
                    target = index.get(op.get("id"))
                    if not target:
                        continue
                    if by == "pup" and target.get("by") != "pup":
                        continue          # PUP never edits Pat's writing
                    if kind_of == "remove":
                        blocks = [b for b in blocks if b is not target]
                        doc["blocks"] = blocks
                        index.pop(op.get("id"), None)
                    else:
                        text = str(op.get("text") or "").strip()
                        if text:
                            target["text"] = text[:2000]
                            target["editedAt"] = now_ms()
                            if op.get("kind") in SHARED_BLOCK_KINDS:
                                target["kind"] = op["kind"]
            doc["blocks"] = blocks
            doc = save_shared(doc)
        self._send_json(doc)

    def h_shared_export(self, note_id):
        """Push the live notes into the shared .docx, for Word.

        Still refuses while the editor holds the document, for the same reason
        the append path does: Document Server would overwrite it silently.
        """
        load_note_or_404(note_id)
        doc = load_shared(note_id)
        md = shared_to_markdown(doc)
        meta = find_scratchpad(note_id, "shared")
        if not meta:
            raise ApiError(404, "this note has no shared scratchpad yet")
        with LOCK:
            meta = load_file_or_404(meta["id"])
            state = office_state(meta)
            if state != "closed":
                raise ApiError(409, "the shared document is open in DAWG OFFICE "
                                    "(%s); close it and export again" % state)
            version = int(meta["version"])
            src = FILES_DIR / ("%s-v%d.docx" % (meta["id"], version))
            blob = src.read_bytes() if src.exists() else blank_docx_bytes("")
            for line in md.splitlines():
                if line.strip():
                    blob = docx_append_paragraph(blob, pup_paragraph_xml(line))
            new_version = version + 1
            dest = FILES_DIR / ("%s-v%d.docx" % (meta["id"], new_version))
            tmp = dest.with_name(dest.name + ".tmp")
            with io.open(tmp, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dest)
            meta["version"] = new_version
            meta["size"] = len(blob)
            meta["updatedAt"] = now_ms()
            meta["hasPreview"] = False
            write_json_atomic(FILES_DIR / (meta["id"] + ".json"), meta)
        self._send_json({"fileId": meta["id"], "version": new_version,
                         "lines": len(md.splitlines())})


Handler.ROUTES = [
    ("GET", re.compile(r"^/api/notes/([^/]+)/shared$"), "h_shared_get"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/shared$"), "h_shared_patch"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/shared/export$"), "h_shared_export"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/pup/flush$"), "h_pup_flush"),
    ("GET", re.compile(r"^/api/classes/([^/]+)/pup$"), "h_pup_state"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/pup$"), "h_pup_post"),
    ("GET", re.compile(r"^/api/notes/([^/]+)/pup$"), "h_pup_list"),
    ("POST", re.compile(r"^/api/pup/([^/]+)/status$"), "h_pup_status"),
    ("GET", re.compile(r"^/api/files/([^/]+)/office-state$"), "h_office_state"),
    ("GET", re.compile(r"^/api/notes/([^/]+)/scratchpad/([^/]+)$"), "h_note_scratchpad"),
    ("GET", re.compile(r"^/api/notes/([^/]+)/materials$"), "h_note_materials"),
    ("POST", re.compile(r"^/api/feedback$"), "h_feedback_create"),
    ("GET", re.compile(r"^/api/feedback$"), "h_feedback_list"),
    ("POST", re.compile(r"^/api/feedback/([^/]+)/status$"), "h_feedback_status"),
    ("POST", re.compile(r"^/api/files/([^/]+)/shares$"), "h_share_create"),
    ("GET", re.compile(r"^/api/files/([^/]+)/shares$"), "h_share_list"),
    ("POST", re.compile(r"^/api/shares/([^/]+)/revoke$"), "h_share_revoke"),
    ("GET", re.compile(r"^/api/share/([^/]+)$"), "h_share_info"),
    ("POST", re.compile(r"^/api/share/([^/]+)/session$"), "h_share_session"),
    ("POST", re.compile(r"^/api/files/([^/]+)/office-session$"), "h_office_session"),
    ("GET", re.compile(r"^/api/office/dl/([^/]+)$"), "h_office_download"),
    ("POST", re.compile(r"^/api/office/cb/([^/]+)$"), "h_office_callback"),
    ("GET", re.compile(r"^/api/files/edit-requests$"), "h_file_edit_requests"),
    ("GET", re.compile(r"^/api/classes/([^/]+)/files$"), "h_files_list"),
    ("POST", re.compile(r"^/api/classes/([^/]+)/files$"), "h_file_upload"),
    ("GET", re.compile(r"^/api/files/([^/]+)/preview\.pdf$"), "h_file_preview_get"),
    ("POST", re.compile(r"^/api/files/([^/]+)/preview$"), "h_file_preview_post"),
    ("POST", re.compile(r"^/api/files/([^/]+)/version$"), "h_file_version_post"),
    ("POST", re.compile(r"^/api/files/([^/]+)/edit-request$"), "h_file_edit_request"),
    ("POST", re.compile(r"^/api/files/([^/]+)/edit-status$"), "h_file_edit_status"),
    ("GET", re.compile(r"^/api/files/([^/]+)$"), "h_file_get"),
    ("DELETE", re.compile(r"^/api/files/([^/]+)$"), "h_file_delete"),
    ("POST", re.compile(r"^/api/suggest/events$"), "h_suggest_events_post"),
    ("GET", re.compile(r"^/api/suggest/titles$"), "h_suggest_titles"),
    ("POST", re.compile(r"^/api/auth/logout$"), "h_auth_logout"),
    ("GET", re.compile(r"^/api/classes$"), "h_classes_list"),
    ("POST", re.compile(r"^/api/classes/([^/]+)/settings$"), "h_class_settings"),
    ("GET", re.compile(r"^/api/classes/([^/]+)/notes$"), "h_notes_list"),
    ("POST", re.compile(r"^/api/classes/([^/]+)/notes$"), "h_note_create"),
    ("GET", re.compile(r"^/api/classes/([^/]+)/docs$"), "h_docs_list"),
    ("POST", re.compile(r"^/api/classes/([^/]+)/docs$"), "h_doc_upload"),
    ("GET", re.compile(r"^/api/notes/([^/]+)$"), "h_note_get"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/pages$"), "h_page_add"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/import$"), "h_note_import"),
    ("POST", re.compile(r"^/api/notes/([^/]+)/recordings$"), "h_recording_upload"),
    ("GET", re.compile(r"^/api/notes/([^/]+)/recordings$"), "h_note_recordings"),
    ("GET", re.compile(r"^/api/pages/([^/]+)$"), "h_page_get"),
    ("PUT", re.compile(r"^/api/pages/([^/]+)$"), "h_page_put"),
    ("GET", re.compile(r"^/api/docs/([^/]+)\.pdf$"), "h_doc_pdf"),
    ("DELETE", re.compile(r"^/api/docs/([^/]+)$"), "h_doc_delete"),
    ("GET", re.compile(r"^/api/recordings/([^/]+)$"), "h_recording_get"),
    ("POST", re.compile(r"^/api/recordings/([^/]+)/transcript$"), "h_transcript_post"),
    ("POST", re.compile(r"^/api/recordings/([^/]+)/status$"), "h_recording_status"),
    ("DELETE", re.compile(r"^/api/recordings/([^/]+)/blob$"), "h_recording_blob_delete"),
    ("GET", re.compile(r"^/api/worker/pending$"), "h_worker_pending"),
    ("POST", re.compile(r"^/api/live/start$"), "h_live_start"),
    ("GET", re.compile(r"^/api/live/active$"), "h_live_active"),
    ("POST", re.compile(r"^/api/live/([^/]+)/chunk$"), "h_live_chunk_upload"),
    ("GET", re.compile(r"^/api/live/([^/]+)/state$"), "h_live_state"),
    ("POST", re.compile(r"^/api/live/([^/]+)/notes$"), "h_live_notes"),
    ("POST", re.compile(r"^/api/live/([^/]+)/stop$"), "h_live_stop"),
    ("GET", re.compile(r"^/api/live/([^/]+)/chunks$"), "h_live_chunks_list"),
    ("GET", re.compile(r"^/api/live/([^/]+)/chunk/(\d+)$"), "h_live_chunk_get"),
    ("GET", re.compile(r"^/api/schedule/now$"), "h_schedule_now"),
    ("GET", re.compile(r"^/api/agenda$"), "h_agenda_list"),
    ("POST", re.compile(r"^/api/agenda/bulk$"), "h_agenda_bulk"),
    ("POST", re.compile(r"^/api/agenda/([^/]+)/done$"), "h_agenda_done"),
]


# ---------------------------------------------------------------------------
# Entry point

def main() -> int:
    global TOKEN
    seed_data_dir()
    TOKEN = load_token()
    if TOKEN is None:
        print("WARNING: no token at %s - /api access is login-session only"
              % TOKEN_FILE, flush=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print("NoteDawg server %s on http://%s:%d (data: %s, static: %s)"
          % (VERSION, HOST, server.server_port, DATA_DIR, STATIC_DIR), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
