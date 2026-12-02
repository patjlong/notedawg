#!/usr/bin/env python3
"""test_server.py - dependency-free self-test for NoteDawg server.py.

Runs on the laptop with any modern Python (3.9+). Starts server.py as a
subprocess on a scratch data dir, scratch token, scratch auth dir, and port
18090, then walks the whole API contract with urllib. Prints PASS/FAIL per
check and exits nonzero if anything failed.

Usage (from the repo root):  python server/test_server.py
"""

import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # bare Windows Python without the tzdata package
    ET = None

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server.py"
SEED_FILE = HERE / "seed_classes.json"
PORT = 18090
BASE = "http://127.0.0.1:%d" % PORT
TOKEN = "fake-notedawg-test-token"  # Local fixture only.

PASSED = 0
FAILED = 0


def check(name, ok, detail=""):
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print("PASS  %s" % name)
    else:
        FAILED += 1
        print("FAIL  %s%s" % (name, ("  [" + str(detail) + "]") if detail else ""))


def req(method, path, body=None, token=TOKEN, headers=None):
    """Returns (status, headers dict, raw bytes). JSON bodies auto-encoded."""
    hdrs = {}
    if token is not None:
        hdrs["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            hdrs.setdefault("Content-Type", "application/octet-stream")
        else:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        payload = e.read()
        e.close()
        return e.code, dict(e.headers), payload


def jreq(method, path, body=None, token=TOKEN, headers=None):
    status, hdrs, raw = req(method, path, body, token, headers)
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = None
    return status, hdrs, parsed


def cookie_value(hdrs):
    """The nd_session value out of a Set-Cookie header, or ''."""
    m = re.search(r"nd_session=([^;]*)", hdrs.get("Set-Cookie") or "")
    return m.group(1) if m else ""


def wait_for_health(proc, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            status, _, body = jreq("GET", "/api/health", token=None)
            if status == 200 and body and body.get("ok") is True:
                return True
        except OSError:
            pass
        time.sleep(0.25)
    return False


def expected_schedule(classes, now):
    """Reference implementation of the /api/schedule/now contract rule, so the
    check passes at ANY hour. Mirrors server.py exactly: in-class when ET now
    (minute granularity) falls within [start-20min, end] of a meeting block
    today, later-starting block wins a window overlap; otherwise classId null
    plus the earliest not-yet-opened block within 12h today."""
    now_min = now.hour * 60 + now.minute
    weekday = now.isoweekday()
    current = None
    upcoming = []
    for cls in classes:
        meeting = cls.get("meeting")
        if not isinstance(meeting, dict) or weekday not in (meeting.get("days") or []):
            continue
        sh, sm = meeting["start"].split(":")
        eh, em = meeting["end"].split(":")
        start_min, end_min = int(sh) * 60 + int(sm), int(eh) * 60 + int(em)
        if start_min - 20 <= now_min <= end_min:
            if current is None or start_min > current[0]:
                current = (start_min, cls, meeting)
        elif now_min < start_min - 20 and start_min - now_min <= 12 * 60:
            upcoming.append((start_min, cls, meeting))
    if current is not None:
        _, cls, meeting = current
        m = re.match(r"^([A-Za-z]+)\s*(\d+)", cls.get("name") or "")
        code = "%s %s" % (m.group(1).upper(), m.group(2)) if m else (cls.get("name") or "").strip()
        return {"classId": cls["id"], "className": cls.get("name") or "",
                "room": meeting.get("room"), "until": meeting.get("end"),
                "suggestedTitle": "%s lecture %s" % (code, now.strftime("%Y-%m-%d"))}
    nxt = None
    if upcoming:
        upcoming.sort(key=lambda t: t[0])
        _, cls, meeting = upcoming[0]
        nxt = {"classId": cls["id"], "className": cls.get("name") or "",
               "room": meeting.get("room"), "startsAt": meeting.get("start")}
    return {"classId": None, "next": nxt}


def write_old_style_classes(data_dir):
    """v1.1 migration fixture: an old classes.json without canvasCourseId or
    meeting, with one marker edit that must survive the boot migration."""
    seed = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    old_classes = []
    for cls in seed:
        old = {k: v for k, v in cls.items() if k not in ("canvasCourseId", "meeting")}
        if old.get("id") == "ds210":
            old["color"] = "#123456"  # marker: migration must not re-seed
        old_classes.append(old)
    data_dir.mkdir(parents=True)
    (data_dir / "classes.json").write_text(
        json.dumps(old_classes), encoding="utf-8")


def main():
    scratch = Path(tempfile.mkdtemp(prefix="notedawg-test-"))
    data_dir = scratch / "data"
    static_dir = scratch / "dist"
    static_dir.mkdir(parents=True)
    write_old_style_classes(data_dir)
    (static_dir / "index.html").write_text(
        "<!doctype html><title>NoteDawg</title>ok", encoding="utf-8")
    token_file = scratch / "token"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    server_log = open(scratch / "server.log", "wb")

    auth_dir = scratch / "auth"  # server must create it on demand
    env = dict(os.environ)
    env.update({
        "NOTEDAWG_HOST": "127.0.0.1",
        "NOTEDAWG_PORT": str(PORT),
        "NOTEDAWG_DATA": str(data_dir),
        "NOTEDAWG_STATIC": str(static_dir),
        "NOTEDAWG_TOKEN_FILE": str(token_file),
        "NOTEDAWG_AUTH_DIR": str(auth_dir),
    })
    proc = subprocess.Popen(
        [sys.executable, str(SERVER)],
        env=env, stdout=server_log, stderr=subprocess.STDOUT)
    try:
        run_checks(proc, data_dir, auth_dir)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        server_log.close()
        if FAILED:
            print("--- server log tail ---")
            log_text = (scratch / "server.log").read_text(
                encoding="utf-8", errors="replace")
            print("\n".join(log_text.splitlines()[-40:]))
        # Windows can hold file handles for a beat after the process exits
        for _ in range(5):
            try:
                shutil.rmtree(scratch)
                break
            except OSError:
                time.sleep(0.5)

    print()
    print("%d passed, %d failed" % (PASSED, FAILED))
    return 1 if FAILED else 0


def run_checks(proc, data_dir, auth_dir):
    if not wait_for_health(proc, 15):
        check("server boots and answers /api/health", False, "no health in 15s")
        return

    # 1. health, no auth required
    status, _, health = jreq("GET", "/api/health", token=None)
    check("health: 200 ok without auth",
          status == 200 and health.get("ok") is True
          and "version" in health and "time" in health, health)
    check("health: version is 1.14.0",
          (health or {}).get("version") == "1.14.0", health)

    # 2. auth rejection
    status, _, body = jreq("GET", "/api/classes", token=None)
    check("auth: 401 without token", status == 401 and "error" in (body or {}), status)
    status, _, _ = jreq("GET", "/api/classes", token="wrong-token")
    check("auth: 401 with wrong token", status == 401, status)

    # 2b. v1.3 login sessions: setup -> cookie -> login -> logout
    status, _, me = jreq("GET", "/api/auth/me", token=None)
    check("auth/me: no auth.json yet -> setupNeeded, not loggedIn",
          status == 200 and me == {"loggedIn": False, "setupNeeded": True}, me)
    status, _, me = jreq("GET", "/api/auth/me")
    check("auth/me: bearer token reads as loggedIn",
          status == 200 and (me or {}).get("loggedIn") is True, me)

    status, _, body = jreq("POST", "/api/auth/setup",
                           {"username": "pat", "password": "short"}, token=None)
    check("auth/setup: 400 on a password under 8 chars",
          status == 400, (status, body))
    status, _, body = jreq("POST", "/api/auth/setup",
                           {"username": "", "password": "longenough"}, token=None)
    check("auth/setup: 400 on an empty username", status == 400, (status, body))

    password = "hunter2hunter2"
    status, hdrs, body = jreq("POST", "/api/auth/setup",
                              {"username": "pat", "password": password},
                              token=None)
    setup_cookie = cookie_value(hdrs)
    set_cookie = hdrs.get("Set-Cookie") or ""
    check("auth/setup: 200 + nd_session cookie with the contract attributes",
          status == 200 and setup_cookie != ""
          and "HttpOnly" in set_cookie and "Secure" in set_cookie
          and "SameSite=Lax" in set_cookie and "Path=/" in set_cookie
          and "Max-Age=7776000" in set_cookie, set_cookie)
    auth_obj = json.loads((auth_dir / "auth.json").read_text(encoding="utf-8"))
    salt = bytes.fromhex(auth_obj.get("salt") or "")
    check("auth/setup: auth.json is a PBKDF2 record (16-byte salt, 600000 iter)",
          auth_obj.get("username") == "pat"
          and auth_obj.get("iterations") == 600000 and len(salt) == 16
          and auth_obj.get("hash") == hashlib.pbkdf2_hmac(
              "sha256", password.encode("utf-8"), salt, 600000).hex(), auth_obj)

    ck = {"Cookie": "nd_session=" + setup_cookie}
    status, _, me = jreq("GET", "/api/auth/me", token=None, headers=ck)
    check("auth/me: setup cookie reads loggedIn with username",
          status == 200 and me == {"loggedIn": True, "setupNeeded": False,
                                   "username": "pat"}, me)

    status, _, body = jreq("POST", "/api/auth/setup",
                           {"username": "pat2", "password": password}, token=None)
    check("auth/setup: second setup is 409", status == 409, (status, body))

    status, hdrs, body = jreq("POST", "/api/auth/login",
                              {"username": "pat", "password": "wrong-password"},
                              token=None)
    check("auth/login: wrong password is 401 with no cookie",
          status == 401 and not hdrs.get("Set-Cookie"), (status, body))
    status, _, body = jreq("POST", "/api/auth/login",
                           {"username": "nobody", "password": password},
                           token=None)
    check("auth/login: wrong username is 401", status == 401, (status, body))

    status, hdrs, body = jreq("POST", "/api/auth/login",
                              {"username": "pat", "password": password},
                              token=None)
    login_cookie = cookie_value(hdrs)
    check("auth/login: right password sets a fresh session cookie",
          status == 200 and login_cookie != ""
          and login_cookie != setup_cookie, hdrs.get("Set-Cookie"))

    ck = {"Cookie": "nd_session=" + login_cookie}
    sessions_file = auth_dir / "sessions.json"
    before = sessions_file.read_bytes()
    status, _, classes = jreq("GET", "/api/classes", token=None, headers=ck)
    check("auth: session cookie authenticates a real endpoint with no bearer",
          status == 200 and isinstance(classes, list) and len(classes) == 6,
          (status, classes))
    check("auth: fresh-session touch is write-throttled (sessions.json untouched)",
          sessions_file.read_bytes() == before, "sessions.json rewritten")
    stored = json.loads(sessions_file.read_text(encoding="utf-8"))
    sess = stored.get(login_cookie) if isinstance(stored, dict) else None
    check("auth: sessions.json maps id -> createdAt/lastSeen/expiresAt (90d)",
          isinstance(sess, dict)
          and set(sess) == {"createdAt", "lastSeen", "expiresAt"}
          and sess["expiresAt"] - sess["lastSeen"] == 90 * 24 * 3600 * 1000,
          sess)

    status, _, _ = jreq("GET", "/api/worker/pending")
    check("auth: bearer token still works alongside sessions",
          status == 200, status)
    status, _, body = jreq("POST", "/api/auth/logout", token=None)
    check("auth/logout: requires a session or token (bare call 401s)",
          status == 401, (status, body))

    status, hdrs, body = jreq("POST", "/api/auth/logout", token=None, headers=ck)
    set_cookie = hdrs.get("Set-Cookie") or ""
    check("auth/logout: 200 and expires the cookie",
          status == 200 and (body or {}).get("ok") is True
          and "nd_session=;" in set_cookie and "Max-Age=0" in set_cookie,
          (status, set_cookie))
    status, _, body = jreq("GET", "/api/classes", token=None, headers=ck)
    check("auth/logout: the dead cookie no longer authenticates (401)",
          status == 401, (status, body))

    bad = {"Cookie": "nd_session=" + "A" * 43}
    status, _, body = jreq("GET", "/api/classes", token=None, headers=bad)
    check("auth: garbage cookie is 401 on protected endpoints",
          status == 401, (status, body))
    status, _, me = jreq("GET", "/api/auth/me", token=None, headers=bad)
    check("auth/me: garbage cookie just reads loggedIn false",
          status == 200 and me == {"loggedIn": False, "setupNeeded": False}, me)

    # 3. classes list (old-style file migrated on boot)
    status, _, classes = jreq("GET", "/api/classes")
    by_id = {c["id"]: c for c in (classes or [])}
    check("classes: 200 with 6 classes",
          status == 200 and len(by_id) == 6, classes)
    check("classes: se310 lockedOff, all recordingAllowed false",
          by_id.get("se310", {}).get("lockedOff") is True
          and all(c.get("recordingAllowed") is False for c in (classes or []))
          and sum(1 for c in (classes or []) if c.get("lockedOff")) == 1,
          by_id.get("se310"))

    # 4. settings 403 on the locked-off class
    status, _, body = jreq("POST", "/api/classes/se310/settings",
                           {"recordingAllowed": True})
    check("settings: 403 for lockedOff se310", status == 403, (status, body))

    # 5. create a note (gets 1 blank page)
    status, _, note = jreq("POST", "/api/classes/ds210/notes",
                           {"title": "Test Lecture"})
    note = note or {}
    check("notes: create returns note with 1 page",
          status == 200 and note.get("classId") == "ds210"
          and note.get("title") == "Test Lecture"
          and len(note.get("pageIds") or []) == 1, note)
    note_id = note.get("id", "")
    first_pid = (note.get("pageIds") or [""])[0]

    status, _, page1 = jreq("GET", "/api/pages/%s" % first_pid)
    page1 = page1 or {}
    check("pages: blank page is plain 612x792 rev 1",
          status == 200 and page1.get("w") == 612 and page1.get("h") == 792
          and page1.get("rev") == 1
          and page1.get("background") == {"type": "blank", "style": "plain"}, page1)

    # 6. add a page after index 0
    status, _, page2 = jreq("POST", "/api/notes/%s/pages" % note_id,
                            {"afterIndex": 0})
    page2 = page2 or {}
    status2, _, note_now = jreq("GET", "/api/notes/%s" % note_id)
    check("pages: add page splices pageIds at index 1",
          status == 200 and status2 == 200
          and (note_now or {}).get("pageIds") == [first_pid, page2.get("id")],
          note_now)

    # 7. PUT page: LWW rev bump + .bak
    page1["strokes"] = [{
        "id": "s1", "tool": "pen", "color": "#ffffff", "size": 2,
        "pts": [[10, 10, 0.5], [20, 20, 0.5]], "t0": 1000, "tRec": None,
    }]
    page1["rev"] = 999  # server must ignore the client-sent rev
    status, _, saved = jreq("PUT", "/api/pages/%s" % first_pid, page1)
    saved = saved or {}
    check("pages: PUT bumps rev to 2 and keeps strokes",
          status == 200 and saved.get("rev") == 2
          and len(saved.get("strokes") or []) == 1, saved)
    bak = data_dir / "pages" / (first_pid + ".json.bak")
    bak_obj = json.loads(bak.read_text(encoding="utf-8")) if bak.is_file() else {}
    check("pages: .bak holds the previous revision (rev 1)",
          bak.is_file() and bak_obj.get("rev") == 1, bak)

    # 8. doc upload (streamed) + Range GET
    pdf_bytes = b"%PDF-1.4 fake notedawg fixture " + bytes(range(97, 122)) * 4
    status, _, doc = jreq(
        "POST", "/api/classes/ds210/docs?name=Lecture%205%20-%20Fake.pdf&pages=3",
        pdf_bytes)
    doc = doc or {}
    check("docs: upload returns DocMeta with byte count",
          status == 200 and doc.get("bytes") == len(pdf_bytes)
          and doc.get("pages") == 3 and doc.get("classId") == "ds210"
          and doc.get("name") == "Lecture 5 - Fake.pdf", doc)
    check("docs: meta carries the streamed body sha256",
          doc.get("sha256") == hashlib.sha256(pdf_bytes).hexdigest(), doc)
    doc_id = doc.get("id", "")

    # 8b. dedupe: identical bytes to the same class return the EXISTING doc
    status, _, dup = jreq(
        "POST", "/api/classes/ds210/docs?name=Renamed%20Copy.pdf&pages=9",
        pdf_bytes)
    dup = dup or {}
    check("docs: duplicate upload is idempotent (same id, original meta)",
          status == 200 and dup.get("id") == doc_id
          and dup.get("name") == "Lecture 5 - Fake.pdf"
          and dup.get("pages") == 3, dup)
    docs_dir = data_dir / "docs"
    check("docs: duplicate left no second blob and no stray tmp",
          len(list(docs_dir.glob("*.pdf"))) == 1
          and not list(docs_dir.glob("*.tmp")), sorted(docs_dir.iterdir()))

    # 8c. same bytes to a DIFFERENT class is a new doc (dedupe is per class)
    status, _, other = jreq(
        "POST", "/api/classes/net230/docs?name=Other.pdf&pages=3", pdf_bytes)
    other = other or {}
    other_id = other.get("id", "")
    check("docs: same bytes for another class create a new doc",
          status == 200 and other.get("classId") == "net230"
          and other_id not in ("", doc_id)
          and other.get("sha256") == doc.get("sha256"), other)

    # 8d. DELETE /api/docs/<id> removes blob + meta, then 404s
    status, _, body = jreq("DELETE", "/api/docs/%s" % other_id)
    check("docs: DELETE returns ok",
          status == 200 and (body or {}).get("ok") is True, (status, body))
    check("docs: DELETE removed blob and meta on disk",
          not (docs_dir / (other_id + ".pdf")).exists()
          and not (docs_dir / (other_id + ".json")).exists(), other_id)
    status, _, _ = jreq("DELETE", "/api/docs/%s" % other_id)
    check("docs: DELETE again is 404", status == 404, status)

    # 8e. legacy DocMeta without sha256: lists fine, never dedupe-matches
    legacy_bytes = b"%PDF-1.4 legacy fixture that predates sha256 dedupe"
    (docs_dir / "legacy-doc-1.pdf").write_bytes(legacy_bytes)
    (docs_dir / "legacy-doc-1.json").write_text(json.dumps({
        "id": "legacy-doc-1", "classId": "ds210", "name": "Legacy.pdf",
        "pages": 1, "bytes": len(legacy_bytes),
        "uploadedAt": 1756000000000}), encoding="utf-8")
    status, _, docs = jreq("GET", "/api/classes/ds210/docs")
    check("docs: legacy meta without sha256 still lists",
          status == 200
          and any(d.get("id") == "legacy-doc-1" for d in (docs or [])), docs)
    status, _, relegacy = jreq(
        "POST", "/api/classes/ds210/docs?name=Legacy.pdf&pages=1",
        legacy_bytes)
    relegacy = relegacy or {}
    check("docs: legacy meta never dedupe-matches; upload creates a new doc",
          status == 200 and relegacy.get("id") != "legacy-doc-1"
          and relegacy.get("sha256")
          == hashlib.sha256(legacy_bytes).hexdigest(), relegacy)

    status, hdrs, raw = req("GET", "/api/docs/%s.pdf" % doc_id)
    check("docs: full GET returns the exact bytes",
          status == 200 and raw == pdf_bytes
          and hdrs.get("Accept-Ranges") == "bytes", status)
    status, hdrs, raw = req("GET", "/api/docs/%s.pdf" % doc_id,
                            headers={"Range": "bytes=10-19"})
    check("docs: Range bytes=10-19 returns 206 with the right slice",
          status == 206 and raw == pdf_bytes[10:20]
          and hdrs.get("Content-Range") == "bytes 10-19/%d" % len(pdf_bytes),
          (status, hdrs.get("Content-Range")))

    # 9. import pages from the doc
    status, _, imp = jreq("POST", "/api/notes/%s/import" % note_id,
                          {"docId": doc_id, "pageCount": 3,
                           "pageSizes": [[612, 792], [540, 720], [612, 792]]})
    imp = imp or {}
    check("import: returns 3 new pageIds",
          status == 200 and len(imp.get("pageIds") or []) == 3, imp)
    status, _, note_now = jreq("GET", "/api/notes/%s" % note_id)
    check("import: note now has 5 pages, imports appended",
          status == 200 and (note_now or {}).get("pageIds", [])[2:] == imp.get("pageIds"),
          note_now)
    status, _, ipage = jreq("GET", "/api/pages/%s" % (imp.get("pageIds") or ["x"])[1])
    ipage = ipage or {}
    check("import: page 2 has pdf background and its own size",
          status == 200 and ipage.get("w") == 540 and ipage.get("h") == 720
          and ipage.get("background") == {"type": "pdf", "docId": doc_id, "page": 2},
          ipage)

    # 10. recording uploads that must be refused
    audio = b"\x00\x01fake-m4a-bytes" * 32
    rec_qs = "?classId=%s&mime=audio/mp4&durationSec=12.5&source=ipad&startedAt=1756400000000"
    status, _, body = jreq("POST", "/api/notes/%s/recordings%s" % (note_id, rec_qs % "se310"),
                           audio)
    check("recordings: 403 for lockedOff se310", status == 403, (status, body))
    status, _, body = jreq("POST", "/api/notes/%s/recordings%s" % (note_id, rec_qs % "ds210"),
                           audio)
    check("recordings: 403 while ds210 recordingAllowed is false",
          status == 403, (status, body))

    # 11. flip ds210 on via settings, then upload for real
    status, _, cls = jreq("POST", "/api/classes/ds210/settings",
                          {"recordingAllowed": True})
    check("settings: ds210 recordingAllowed flips true",
          status == 200 and (cls or {}).get("recordingAllowed") is True, cls)
    status, _, rec = jreq("POST", "/api/notes/%s/recordings%s" % (note_id, rec_qs % "ds210"),
                          audio)
    rec = rec or {}
    check("recordings: upload OK once allowed (status=uploaded)",
          status == 200 and rec.get("status") == "uploaded"
          and rec.get("durationSec") == 12.5 and rec.get("source") == "ipad"
          and rec.get("startedAt") == 1756400000000, rec)
    rec_id = rec.get("id", "")
    blob = data_dir / "audio" / (rec_id + ".m4a")
    check("recordings: blob streamed to audio/<id>.m4a",
          blob.is_file() and blob.stat().st_size == len(audio), blob)

    status, hdrs, raw = req("GET", "/api/recordings/%s" % rec_id,
                            headers={"Range": "bytes=0-9"})
    check("recordings: Range GET returns 206 with first 10 bytes",
          status == 206 and raw == audio[:10], status)

    # 11b. note recordings listing for tap-to-replay (v1.2)
    rec_qs2 = ("?classId=ds210&mime=audio/mp4&durationSec=3.5&source=laptop"
               "&startedAt=1756300000000")
    status, _, rec_early = jreq(
        "POST", "/api/notes/%s/recordings%s" % (note_id, rec_qs2), audio)
    rec_early = rec_early or {}
    check("recordings: second upload OK (earlier startedAt)",
          status == 200 and rec_early.get("startedAt") == 1756300000000,
          rec_early)
    status, _, recs = jreq("GET", "/api/notes/%s/recordings" % note_id)
    rec_ids = [r.get("id") for r in (recs or [])]
    check("recordings: note listing has both, sorted startedAt asc",
          status == 200 and rec_ids == [rec_early.get("id"), rec_id], recs)
    status, _, _ = jreq("GET", "/api/notes/nope-note/recordings")
    check("recordings: listing for an unknown note is 404", status == 404,
          status)

    # 12. worker pending shows the fresh recording and the doc
    status, _, pending = jreq("GET", "/api/worker/pending")
    pending = pending or {}
    check("worker: pending lists the uploaded recording and the doc",
          status == 200
          and any(r.get("id") == rec_id for r in pending.get("recordings") or [])
          and any(d.get("id") == doc_id for d in pending.get("docs") or []), pending)

    # 13. transcript POST flips status to transcribed
    transcript = "Today we hardened a very fake operating system.".encode("utf-8")
    status, _, body = jreq("POST", "/api/recordings/%s/transcript" % rec_id, transcript)
    check("worker: transcript POST returns ok",
          status == 200 and (body or {}).get("ok") is True, (status, body))
    meta = json.loads((data_dir / "audio" / (rec_id + ".json")).read_text(encoding="utf-8"))
    txt = data_dir / "transcripts" / (rec_id + ".txt")
    check("worker: status flipped to transcribed and transcript file written",
          meta.get("status") == "transcribed"
          and meta.get("transcriptFile") == "transcripts/%s.txt" % rec_id
          and txt.is_file() and txt.read_bytes() == transcript, meta)
    status, _, pending = jreq("GET", "/api/worker/pending")
    check("worker: transcribed recording left the pending list",
          status == 200
          and not any(r.get("id") == rec_id
                      for r in (pending or {}).get("recordings") or []), pending)

    # 13b. status POST (worker marks it noted)
    status, _, meta = jreq("POST", "/api/recordings/%s/status" % rec_id,
                           {"status": "noted",
                            "styleNoteVaultPath": "Personal/01 School/x.md"})
    meta = meta or {}
    check("worker: status POST sets noted + styleNoteVaultPath",
          status == 200 and meta.get("status") == "noted"
          and meta.get("styleNoteVaultPath") == "Personal/01 School/x.md", meta)

    # 14. DELETE blob keeps the meta, removes the audio
    status, _, body = jreq("DELETE", "/api/recordings/%s/blob" % rec_id)
    check("recordings: DELETE blob returns ok",
          status == 200 and (body or {}).get("ok") is True, (status, body))
    check("recordings: blob gone, meta JSON stays",
          not blob.exists()
          and (data_dir / "audio" / (rec_id + ".json")).is_file(), blob)
    status, _, _ = req("GET", "/api/recordings/%s" % rec_id)
    check("recordings: GET after blob delete is 404", status == 404, status)

    # 15. static SPA fallback
    status, _, raw = req("GET", "/some/client/route", token=None)
    check("static: SPA fallback serves index.html without auth",
          status == 200 and b"NoteDawg" in raw, status)

    # 16. v1.1 seed fields + boot migration
    seed = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    seed_ok = len(seed) == 6 and all(
        isinstance(c.get("canvasCourseId"), int)
        and isinstance(c.get("meeting"), dict)
        and isinstance(c["meeting"].get("days"), list)
        and all(isinstance(d, int) and 1 <= d <= 5 for d in c["meeting"]["days"])
        and re.match(r"^\d{2}:\d{2}$", c["meeting"].get("start") or "")
        and re.match(r"^\d{2}:\d{2}$", c["meeting"].get("end") or "")
        and (c["meeting"].get("room") or "")
        for c in seed)
    check("v1.1 seed: all 6 classes carry canvasCourseId + meeting (se310 too)",
          seed_ok, seed)

    status, _, classes = jreq("GET", "/api/classes")
    by_id = {c["id"]: c for c in (classes or [])}
    seed_by_id = {c["id"]: c for c in seed}
    migrated_ok = status == 200 and all(
        by_id.get(cid, {}).get("canvasCourseId") == seed_by_id[cid]["canvasCourseId"]
        and by_id.get(cid, {}).get("meeting") == seed_by_id[cid]["meeting"]
        for cid in seed_by_id)
    check("v1.1 migration: old classes.json gained canvasCourseId + meeting",
          migrated_ok, classes)
    check("v1.1 migration: stored values preserved (ds210 marker color)",
          by_id.get("ds210", {}).get("color") == "#123456", by_id.get("ds210"))

    if ET is None:
        check("v1.1: America/New_York tz data available",
              False, "zoneinfo failed; run: %s -m pip install tzdata" % sys.executable)
        return

    # 17. /api/schedule/now matches the reference rule at any hour. The server
    # reads its clock between our two reads, so either reference must match.
    t_before = datetime.datetime.now(ET)
    status, _, sched = jreq("GET", "/api/schedule/now")
    t_after = datetime.datetime.now(ET)
    ref_before = expected_schedule(classes, t_before)
    ref_after = expected_schedule(classes, t_after)
    check("schedule: now endpoint matches the inlined reference rule",
          status == 200 and sched in (ref_before, ref_after),
          (sched, ref_after))
    check("schedule: null-or-class shape",
          isinstance(sched, dict)
          and (("suggestedTitle" in sched and sched.get("classId"))
               or (sched.get("classId") is None and "next" in sched)), sched)

    # 18. agenda: bulk upsert, range GET, done toggle, done preservation
    today = datetime.datetime.now(ET).date()
    d1 = (today + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    d6 = (today + datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    d100 = (today + datetime.timedelta(days=100)).strftime("%Y-%m-%d")
    item_a = {"id": "canvas-a111", "date": d1, "time": "23:59", "classId": "ds210",
              "title": "HW 1 - subnetting", "kind": "assignment", "points": 10,
              "url": "https://canvas.example.com/courses/900001/assignments/111",
              "source": "canvas", "done": False, "updatedAt": 1}
    item_b = {"id": "canvas-e222", "date": d6, "time": None, "classId": "net230",
              "title": "Guest speaker", "kind": "event", "points": None,
              "url": "https://canvas.example.com/calendar?event_id=222",
              "source": "canvas", "done": False, "updatedAt": 1}
    item_c = {"id": "lect-deadbeef-1", "date": d100, "time": None,
              "classId": "ds210", "title": "Re-read ch. 4",
              "kind": "lecture-action", "points": None, "url": None,
              "source": "lecture", "done": False, "updatedAt": 1}
    status, _, resp = jreq("POST", "/api/agenda/bulk",
                           {"items": [item_a, item_b, item_c]})
    check("agenda: bulk upsert returns upserted=3",
          status == 200 and (resp or {}).get("upserted") == 3, resp)

    status, _, items = jreq("GET", "/api/agenda?from=%s&to=%s" % (d1, d6))
    ids = [i.get("id") for i in (items or [])]
    check("agenda: range GET inclusive on both ends, sorted, outside excluded",
          status == 200 and ids == ["canvas-a111", "canvas-e222"], items)
    stamped = next((i for i in (items or []) if i.get("id") == "canvas-a111"), {})
    check("agenda: server stamps updatedAt on upsert (client value ignored)",
          isinstance(stamped.get("updatedAt"), int)
          and stamped["updatedAt"] > 1700000000000, stamped)

    status, _, items = jreq("GET", "/api/agenda")  # defaults: today .. +60d
    ids = set(i.get("id") for i in (items or []))
    check("agenda: default range is the next 60 days",
          status == 200 and {"canvas-a111", "canvas-e222"} <= ids
          and "lect-deadbeef-1" not in ids, ids)

    status, _, body = jreq("POST", "/api/agenda/bulk",
                           {"items": [dict(item_a, kind="homework")]})
    check("agenda: bulk rejects an unknown kind with 400", status == 400,
          (status, body))

    status, _, item = jreq("POST", "/api/agenda/canvas-a111/done", {"done": True})
    check("agenda: done toggle returns the item with done=true",
          status == 200 and (item or {}).get("done") is True, item)
    status, _, body = jreq("POST", "/api/agenda/nope-404/done", {"done": True})
    check("agenda: done on an unknown id is 404", status == 404, (status, body))
    status, _, body = jreq("POST", "/api/agenda/canvas-a111/done", {})
    check("agenda: done without a bool is 400", status == 400, (status, body))

    # upsert replaces the stored item: a naive re-upsert resets done ...
    status, _, _ = jreq("POST", "/api/agenda/bulk", {"items": [item_a]})
    status2, _, items = jreq("GET", "/api/agenda?from=%s&to=%s" % (d1, d1))
    got = next((i for i in (items or []) if i.get("id") == "canvas-a111"), {})
    check("agenda: bulk upsert replaces the stored item (done resets)",
          status == 200 and status2 == 200 and got.get("done") is False, got)

    # ... so the worker's carry-forward flow must preserve it: GET the full
    # agenda first, reapply done by id, then re-upsert (API-CONTRACT v1.1).
    jreq("POST", "/api/agenda/canvas-a111/done", {"done": True})
    status, _, existing = jreq("GET", "/api/agenda?from=1970-01-01&to=9999-12-31")
    done_by_id = {i["id"]: i.get("done") for i in (existing or [])}
    fresh = dict(item_a)
    fresh["done"] = bool(done_by_id.get(fresh["id"], False))
    status2, _, _ = jreq("POST", "/api/agenda/bulk", {"items": [fresh]})
    status3, _, items = jreq("GET", "/api/agenda?from=%s&to=%s" % (d1, d1))
    got = next((i for i in (items or []) if i.get("id") == "canvas-a111"), {})
    check("agenda: worker-style carry-forward preserves done across re-upsert",
          status == 200 and status2 == 200 and status3 == 200
          and got.get("done") is True, got)

    agenda_file = data_dir / "agenda.json"
    stored = (json.loads(agenda_file.read_text(encoding="utf-8"))
              if agenda_file.is_file() else None)
    check("agenda: stored on disk as a map id -> item",
          isinstance(stored, dict) and "canvas-e222" in stored, type(stored))

    # 19. v1.4 live lecture sessions ---------------------------------------

    # auth required on every live endpoint
    for method, path, body in [
        ("POST", "/api/live/start", {"noteId": note_id, "classId": "ds210"}),
        ("GET", "/api/live/active", None),
        ("GET", "/api/live/x/state", None),
        ("POST", "/api/live/x/chunk?seq=1&mime=audio/mp4", b"x"),
        ("POST", "/api/live/x/notes", {"notes": []}),
        ("POST", "/api/live/x/stop", None),
        ("GET", "/api/live/x/chunks?after=0", None),
        ("GET", "/api/live/x/chunk/1", None),
    ]:
        status, _, _ = jreq(method, path, body, token=None)
        check("live: %s %s requires auth (401)" % (method, path.split("?")[0]),
              status == 401, status)

    # recording-policy gate reused from recordings (server-enforced)
    status, _, body = jreq("POST", "/api/live/start",
                           {"noteId": note_id, "classId": "se310"})
    check("live: start 403 for lockedOff se310", status == 403, (status, body))
    status, _, body = jreq("POST", "/api/live/start",
                           {"noteId": note_id, "classId": "net230"})
    check("live: start 403 while net230 recordingAllowed is false",
          status == 403, (status, body))

    # 404s on unknown ids
    status, _, _ = jreq("POST", "/api/live/start",
                        {"noteId": note_id, "classId": "nope-class"})
    check("live: start with an unknown class is 404", status == 404, status)
    status, _, _ = jreq("POST", "/api/live/start",
                        {"noteId": "nope-note", "classId": "ds210"})
    check("live: start with an unknown note is 404", status == 404, status)
    for method, path, body in [
        ("GET", "/api/live/nope-live/state", None),
        ("POST", "/api/live/nope-live/chunk?seq=1&mime=audio/mp4", b"\x00"),
        ("POST", "/api/live/nope-live/notes", {"notes": []}),
        ("POST", "/api/live/nope-live/stop", None),
        ("GET", "/api/live/nope-live/chunks?after=0", None),
        ("GET", "/api/live/nope-live/chunk/1", None),
    ]:
        status, _, _ = jreq(method, path, body)
        check("live: %s %s on unknown liveId is 404"
              % (method, path.split("?")[0]), status == 404, status)

    # happy path: start (ds210 recordingAllowed was flipped true above)
    status, _, resp = jreq("POST", "/api/live/start",
                           {"noteId": note_id, "classId": "ds210"})
    live_id = (resp or {}).get("liveId") or ""
    check("live: start returns a uuid4-hex liveId",
          status == 200 and re.fullmatch(r"[0-9a-f]{32}", live_id) is not None,
          resp)
    live_root = data_dir / "live" / live_id
    meta0 = (json.loads((live_root / "meta.json").read_text(encoding="utf-8"))
             if (live_root / "meta.json").is_file() else {})
    check("live: meta.json has the LiveSession shape (live, counters at 0)",
          meta0.get("liveId") == live_id and meta0.get("noteId") == note_id
          and meta0.get("classId") == "ds210" and meta0.get("status") == "live"
          and meta0.get("lastSeq") == 0 and meta0.get("consumedSeq") == 0
          and isinstance(meta0.get("startedAt"), int), meta0)
    notes0 = (json.loads((live_root / "notes.json").read_text(encoding="utf-8"))
              if (live_root / "notes.json").is_file() else None)
    check("live: notes.json starts empty",
          notes0 == {"notes": [], "transcriptTail": []}, notes0)

    # 3 complete standalone chunk uploads (seq 2 arrives as webm)
    chunks = {1: (b"\x01live-chunk-one " * 24, "audio/mp4"),
              2: (b"\x02live-chunk-two " * 24, "audio/webm"),
              3: (b"\x03live-chunk-three " * 24, "audio/mp4")}
    for seq in (1, 2, 3):
        blob, mime = chunks[seq]
        status, _, resp = jreq(
            "POST", "/api/live/%s/chunk?seq=%d&mime=%s" % (live_id, seq, mime),
            blob)
        check("live: chunk %d upload returns ok + lastSeq %d" % (seq, seq),
              status == 200 and (resp or {}).get("ok") is True
              and (resp or {}).get("lastSeq") == seq, resp)
    check("live: chunks streamed to chunk-<seq>.<ext> (ext follows mime)",
          (live_root / "chunk-1.m4a").is_file()
          and (live_root / "chunk-1.m4a").stat().st_size == len(chunks[1][0])
          and (live_root / "chunk-2.webm").is_file()
          and (live_root / "chunk-3.m4a").is_file()
          and not list(live_root.glob("*.tmp")),
          sorted(p.name for p in live_root.iterdir()))
    status, _, _ = jreq("POST", "/api/live/%s/chunk?mime=audio/mp4" % live_id,
                        b"x")
    check("live: chunk without seq is 400", status == 400, status)
    status, _, _ = jreq("POST",
                        "/api/live/%s/chunk?seq=0&mime=audio/mp4" % live_id,
                        b"x")
    check("live: chunk with seq=0 is 400", status == 400, status)

    # worker-style pull: list after=0, download one, then list after=2
    status, _, listing = jreq("GET", "/api/live/%s/chunks?after=0" % live_id)
    check("live: chunks after=0 lists all three with their upload mimes",
          status == 200 and listing == [{"seq": 1, "mime": "audio/mp4"},
                                        {"seq": 2, "mime": "audio/webm"},
                                        {"seq": 3, "mime": "audio/mp4"}],
          listing)
    status, _, listing = jreq("GET", "/api/live/%s/chunks?after=2" % live_id)
    check("live: chunks after=2 lists only seq 3",
          status == 200 and listing == [{"seq": 3, "mime": "audio/mp4"}],
          listing)
    status, hdrs, raw = req("GET", "/api/live/%s/chunk/2" % live_id)
    check("live: chunk download returns the exact bytes with the upload mime",
          status == 200 and raw == chunks[2][0]
          and hdrs.get("Content-Type") == "audio/webm",
          (status, hdrs.get("Content-Type")))
    status, _, _ = req("GET", "/api/live/%s/chunk/9" % live_id)
    check("live: downloading a never-uploaded chunk is 404", status == 404,
          status)

    # notes append + dedupe by normalized text (lowercase, collapsed spaces)
    batch1 = [
        {"t": "00:12", "kind": "topic", "text": "Subnetting review"},
        {"t": "00:48", "kind": "definition",
         "text": "CIDR means Classless Inter-Domain Routing"},
        {"t": "01:05", "kind": "deadline", "text": "Quiz Friday on chapter 4"},
    ]
    status, _, lmeta = jreq("POST", "/api/live/%s/notes" % live_id,
                            {"notes": batch1,
                             "transcriptTail": ["so subnetting", "lets us split"],
                             "consumedSeq": 2})
    check("live: notes POST returns meta with consumedSeq advanced to 2",
          status == 200 and (lmeta or {}).get("consumedSeq") == 2
          and (lmeta or {}).get("liveId") == live_id, lmeta)
    long_tail = ["tail line %02d" % i for i in range(15)]
    batch2 = [
        {"t": "01:30", "kind": "topic", "text": "  subnetting   REVIEW "},
        {"t": "01:44", "kind": "date", "text": "Midterm is October 15"},
    ]
    status, _, lmeta = jreq("POST", "/api/live/%s/notes" % live_id,
                            {"notes": batch2, "transcriptTail": long_tail,
                             "consumedSeq": 3})
    check("live: second notes POST accepted (consumedSeq 3)",
          status == 200 and (lmeta or {}).get("consumedSeq") == 3, lmeta)
    status, _, lmeta = jreq("POST", "/api/live/%s/notes" % live_id,
                            {"notes": [], "consumedSeq": 1})
    check("live: consumedSeq is monotonic (a stale 1 keeps 3)",
          status == 200 and (lmeta or {}).get("consumedSeq") == 3, lmeta)
    status, _, body = jreq("POST", "/api/live/%s/notes" % live_id,
                           {"notes": [{"t": "00:01", "kind": "vibes",
                                       "text": "x"}]})
    check("live: unknown note kind is 400", status == 400, (status, body))
    status, _, body = jreq("POST", "/api/live/%s/notes" % live_id,
                           {"notes": [{"t": "1:2", "kind": "note",
                                       "text": "x"}]})
    check("live: malformed t offset is 400", status == 400, (status, body))

    # state reflects notes + consumedSeq + transcriptTail
    status, _, state = jreq("GET", "/api/live/%s/state" % live_id)
    state = state or {}
    texts = [n.get("text") for n in state.get("notes") or []]
    check("live: state shows 4 notes, dupe dropped, order preserved",
          status == 200 and texts == [
              "Subnetting review",
              "CIDR means Classless Inter-Domain Routing",
              "Quiz Friday on chapter 4",
              "Midterm is October 15"], state.get("notes"))
    check("live: state carries status/lastSeq/consumedSeq + 12-line tail",
          state.get("status") == "live" and state.get("lastSeq") == 3
          and state.get("consumedSeq") == 3
          and state.get("transcriptTail") == long_tail[-12:], state)

    # active list -> stop -> active empties; stop is idempotent
    status, _, active = jreq("GET", "/api/live/active")
    check("live: active list carries the running session",
          status == 200
          and [m.get("liveId") for m in (active or [])] == [live_id], active)
    status, _, lmeta = jreq("POST", "/api/live/%s/stop" % live_id)
    lmeta = lmeta or {}
    stopped_at = lmeta.get("stoppedAt")
    check("live: stop sets status stopped with a stoppedAt stamp",
          status == 200 and lmeta.get("status") == "stopped"
          and isinstance(stopped_at, int), lmeta)
    status, _, lmeta = jreq("POST", "/api/live/%s/stop" % live_id)
    check("live: stop is idempotent (stoppedAt unchanged)",
          status == 200 and (lmeta or {}).get("stoppedAt") == stopped_at,
          lmeta)
    status, _, active = jreq("GET", "/api/live/active")
    check("live: active list empties after stop",
          status == 200 and active == [], active)
    status, _, body = jreq(
        "POST", "/api/live/%s/chunk?seq=4&mime=audio/mp4" % live_id, b"\x04late")
    check("live: chunk upload after stop is 409", status == 409, (status, body))
    status, _, lmeta = jreq("POST", "/api/live/%s/notes" % live_id,
                            {"notes": [{"t": "02:00", "kind": "note",
                                        "text": "final drain note"}],
                             "consumedSeq": 3})
    check("live: notes POST still lands after stop (worker drains the tail)",
          status == 200 and (lmeta or {}).get("status") == "stopped", lmeta)

    # 24h purge rule: doctor this session's stoppedAt to 25h ago, then make
    # any live mutation and watch the chunks (and only the chunks) go.
    meta_file = live_root / "meta.json"
    doctored = json.loads(meta_file.read_text(encoding="utf-8"))
    doctored["stoppedAt"] = int(time.time() * 1000) - 25 * 3600 * 1000
    meta_file.write_text(json.dumps(doctored), encoding="utf-8")
    status, _, resp = jreq("POST", "/api/live/start",
                           {"noteId": note_id, "classId": "ds210"})
    live_b = (resp or {}).get("liveId") or ""
    check("live: control session starts (this mutation runs the purge pass)",
          status == 200 and live_b != "", resp)
    check("live: purge removed the stale session's chunk files",
          not list(live_root.glob("chunk-*")),
          sorted(p.name for p in live_root.iterdir()))
    check("live: purge keeps meta.json + notes.json",
          (live_root / "meta.json").is_file()
          and (live_root / "notes.json").is_file(),
          sorted(p.name for p in live_root.iterdir()))
    status, _, listing = jreq("GET", "/api/live/%s/chunks?after=0" % live_id)
    check("live: purged session lists no chunks",
          status == 200 and listing == [], listing)
    status, _, _ = req("GET", "/api/live/%s/chunk/1" % live_id)
    check("live: purged chunk download is 404", status == 404, status)
    status, _, state = jreq("GET", "/api/live/%s/state" % live_id)
    check("live: notes survive the purge (state still serves all 5)",
          status == 200 and len((state or {}).get("notes") or []) == 5
          and (state or {}).get("status") == "stopped", state)

    # a session stopped under 24h keeps its chunks through a purge pass
    b_root = data_dir / "live" / live_b
    status, _, _ = jreq(
        "POST", "/api/live/%s/chunk?seq=1&mime=audio/mp4" % live_b,
        chunks[1][0])
    status2, _, _ = jreq("POST", "/api/live/%s/stop" % live_b)
    status3, _, _ = jreq("POST", "/api/live/%s/notes" % live_b, {"notes": []})
    check("live: a session stopped under 24h keeps its chunks after a purge",
          status == 200 and status2 == 200 and status3 == 200
          and (b_root / "chunk-1.m4a").is_file(),
          sorted(p.name for p in b_root.iterdir()))


    # ---- v1.10: scratchpads + materials ---------------------------------
    #
    # The scratchpad endpoint must be idempotent: the client asks on every
    # mount, so a second call returning a NEW document would silently strand
    # whatever was typed into the first one.

    status, _, note_sp = jreq("POST", "/api/classes/ds210/notes",
                              {"title": "scratchpad test note"})
    sp_note_id = (note_sp or {}).get("id")
    check("v1.10: made a note to hang scratchpads off", status == 200 and sp_note_id, note_sp)

    status, _, mine1 = jreq("GET", "/api/notes/%s/scratchpad/mine" % sp_note_id)
    check("scratchpad: creates the private pad on first ask",
          status == 200 and (mine1 or {}).get("scratchpad") == "mine"
          and (mine1 or {}).get("ext") == "docx"
          and (mine1 or {}).get("noteId") == sp_note_id, mine1)

    status, _, mine2 = jreq("GET", "/api/notes/%s/scratchpad/mine" % sp_note_id)
    check("scratchpad: second ask returns the SAME document, never a new one",
          status == 200 and (mine2 or {}).get("id") == (mine1 or {}).get("id"), mine2)

    # The shared pad is PUP's surface, so from v1.12 it requires PUP to be
    # enabled for the class. Off by default, which is the point.
    status, _, _ = jreq("GET", "/api/notes/%s/scratchpad/shared" % sp_note_id)
    check("scratchpad: the shared pad is refused while PUP is off for the class",
          status == 403, status)

    _cls_path = data_dir / "classes.json"
    _saved_cls = json.loads(_cls_path.read_text(encoding="utf-8"))
    _tmp_cls = json.loads(json.dumps(_saved_cls))
    for _c in (_tmp_cls.values() if isinstance(_tmp_cls, dict) else _tmp_cls):
        if _c.get("id") == "ds210":
            _c["pupAllowed"] = True
    _cls_path.write_text(json.dumps(_tmp_cls), encoding="utf-8")

    status, _, shared = jreq("GET", "/api/notes/%s/scratchpad/shared" % sp_note_id)
    check("scratchpad: with PUP enabled the shared pad is a separate document",
          status == 200 and (shared or {}).get("scratchpad") == "shared"
          and (shared or {}).get("id") != (mine1 or {}).get("id"), shared)

    _cls_path.write_text(json.dumps(_saved_cls), encoding="utf-8")

    status, _, body = req("GET", "/api/files/%s" % (mine1 or {}).get("id"))
    check("scratchpad: the generated .docx is a real zip (PK header)",
          status == 200 and body[:2] == b"PK", body[:16])

    status, _, _ = jreq("GET", "/api/notes/%s/scratchpad/bogus" % sp_note_id)
    check("scratchpad: unknown kind is 404, not a third document",
          status == 404, status)

    status, _, mats = jreq("GET", "/api/notes/%s/materials" % sp_note_id)
    keys = [g.get("key") for g in (mats or {}).get("groups") or []]
    check("materials: returns the four labelled groups",
          status == 200 and keys == ["decks", "files", "canvas", "notes"], keys)

    files_group = next((g for g in (mats or {}).get("groups") or []
                        if g.get("key") == "files"), {})
    sp_ids = {(mine1 or {}).get("id"), (shared or {}).get("id")}
    check("materials: scratchpads are excluded from the documents list",
          not (sp_ids & {i.get("id") for i in files_group.get("items") or []}),
          files_group)

    status, _, _ = jreq("GET", "/api/notes/does-not-exist/materials")
    check("materials: unknown note is 404", status == 404, status)


    # ---- v1.12: PUP policy, liveness, proposals -------------------------
    #
    # Policy is the whole point: for a class where AI is barred, a PUP
    # proposal must be IMPOSSIBLE, not merely hidden.

    status, _, st = jreq("GET", "/api/classes/pm340/pup")
    check("pup: fictional locked class reports AI assistance off",
          status == 200 and (st or {}).get("lockedOff") is True
          and (st or {}).get("allowed") is False, st)

    status, _, st = jreq("GET", "/api/classes/ds210/pup")
    check("pup: an un-enabled class reports not allowed, with a reason",
          status == 200 and (st or {}).get("allowed") is False
          and (st or {}).get("reason"), st)

    status, _, note_p = jreq("POST", "/api/classes/pm340/notes",
                             {"title": "pup policy test"})
    pup_note = (note_p or {}).get("id")
    status, _, _ = jreq("POST", "/api/notes/%s/pup" % pup_note,
                        {"proposals": [{"kind": "definition", "text": "x"}]})
    check("pup: posting a proposal to a locked class is 403", status == 403, status)

    status, _, _ = jreq("GET", "/api/notes/%s/scratchpad/shared" % pup_note)
    check("pup: the SHARED scratchpad cannot even be created for a locked class",
          status == 403, status)

    status, _, mine_ok = jreq("GET", "/api/notes/%s/scratchpad/mine" % pup_note)
    check("pup: the PRIVATE scratchpad still works there (only PUP is barred)",
          status == 200 and (mine_ok or {}).get("scratchpad") == "mine", mine_ok)

    # a class with no PUP fields at all must DENY, not default on
    cls_path = data_dir / "classes.json"
    saved = json.loads(cls_path.read_text(encoding="utf-8"))
    stripped = json.loads(json.dumps(saved))
    for c in (stripped.values() if isinstance(stripped, dict) else stripped):
        c.pop("pupAllowed", None)
        c.pop("pupLockedOff", None)
    cls_path.write_text(json.dumps(stripped), encoding="utf-8")
    status, _, _ = jreq("POST", "/api/notes/%s/pup" % pup_note,
                        {"proposals": [{"kind": "definition", "text": "x"}]})
    check("pup: a class record predating the fields DENIES (fail closed)",
          status == 403, status)
    cls_path.write_text(json.dumps(saved), encoding="utf-8")

    # now enable one class and exercise the feed
    for c in (saved.values() if isinstance(saved, dict) else saved):
        if c.get("id") == "ds210":
            c["pupAllowed"] = True
    cls_path.write_text(json.dumps(saved), encoding="utf-8")

    status, _, note_ok = jreq("POST", "/api/classes/ds210/notes",
                              {"title": "pup feed test"})
    feed_note = (note_ok or {}).get("id")
    status, _, made = jreq("POST", "/api/notes/%s/pup" % feed_note, {"proposals": [
        {"kind": "definition", "text": "Defense in depth means layering controls.",
         "basis": "defense in depth", "t": "12:04", "confidence": "high"},
        {"kind": "banana", "text": "unknown kind falls back rather than 400"},
        {"kind": "deadline", "text": ""},
    ]})
    created = (made or {}).get("created") or []
    check("pup: valid proposals stored, empty text dropped, odd kind coerced",
          status == 200 and len(created) == 2
          and created[1]["kind"] == "connection", made)
    check("pup: the basis quote is kept so a proposal can be checked",
          created and created[0].get("basis") == "defense in depth", created[:1])

    status, _, listed = jreq("GET", "/api/notes/%s/pup?status=new" % feed_note)
    check("pup: new proposals list for the note",
          status == 200 and len(listed or []) == 2, listed)

    status, _, kept = jreq("POST", "/api/pup/%s/status" % created[0]["id"],
                           {"status": "kept"})
    check("pup: keeping a proposal moves it out of the new queue",
          status == 200 and (kept or {}).get("status") == "kept", kept)
    status, _, listed2 = jreq("GET", "/api/notes/%s/pup?status=new" % feed_note)
    check("pup: the kept one is gone from new", len(listed2 or []) == 1, listed2)

    status, _, _ = jreq("POST", "/api/pup/%s/status" % created[0]["id"],
                        {"status": "sideways"})
    check("pup: an invalid status is 400", status == 400, status)

    # ---- office liveness: the state machine that protects PUP's writes ----
    #
    # The dangerous case is "draining": the last editor has gone but Document
    # Server has NOT finished saving. Reading that as closed loses the append.

    status, _, sp = jreq("GET", "/api/notes/%s/scratchpad/shared" % feed_note)
    live_fid = (sp or {}).get("id")
    status, _, ost = jreq("GET", "/api/files/%s/office-state" % live_fid)
    check("liveness: a document never opened is unknown, and NOT safe",
          status == 200 and (ost or {}).get("state") == "unknown"
          and (ost or {}).get("safeToAppend") is False, ost)

    fmeta = json.loads((data_dir / "files" / (live_fid + ".json")).read_text())
    def set_office(**kw):
        m = json.loads((data_dir / "files" / (live_fid + ".json")).read_text())
        blk = m.get("office") or {}
        blk.update(kw)
        m["office"] = blk
        (data_dir / "files" / (live_fid + ".json")).write_text(json.dumps(m))

    now = int(time.time() * 1000)
    set_office(lastCallbackAt=now, openUsers=["owner"], drainingSince=None, closedAt=None)
    status, _, ost = jreq("GET", "/api/files/%s/office-state" % live_fid)
    check("liveness: someone editing reads as open",
          (ost or {}).get("state") == "open" and not (ost or {}).get("safeToAppend"), ost)

    set_office(lastCallbackAt=now, openUsers=[], drainingSince=now, closedAt=None)
    status, _, ost = jreq("GET", "/api/files/%s/office-state" % live_fid)
    check("liveness: last editor gone but not yet saved reads as DRAINING, not safe",
          (ost or {}).get("state") == "draining"
          and (ost or {}).get("safeToAppend") is False, ost)

    set_office(lastCallbackAt=now, openUsers=[], drainingSince=None, closedAt=now)
    status, _, ost = jreq("GET", "/api/files/%s/office-state" % live_fid)
    check("liveness: closed but still settling is NOT yet safe (save may land)",
          (ost or {}).get("safeToAppend") is False, ost)

    old = now - 60000
    set_office(lastCallbackAt=old, openUsers=[], drainingSince=None, closedAt=old)
    status, _, ost = jreq("GET", "/api/files/%s/office-state" % live_fid)
    check("liveness: closed and settled is finally safe to append",
          (ost or {}).get("state") == "closed"
          and (ost or {}).get("safeToAppend") is True, ost)

    stale = now - (20 * 60000)
    set_office(lastCallbackAt=stale, openUsers=["owner"], drainingSince=None, closedAt=None)
    status, _, ost = jreq("GET", "/api/files/%s/office-state" % live_fid)
    check("liveness: a session nobody has heard from goes unknown, not open forever",
          (ost or {}).get("state") == "unknown", ost)


    # ---- v1.13: PUP writes into the shared pad ---------------------------
    #
    # The whole point is that it refuses while the document is open. That
    # failure is silent in production: Document Server holds its own copy and
    # overwrites anything written underneath it.

    set_office(lastCallbackAt=now, openUsers=["owner"], drainingSince=None, closedAt=None)
    status, _, resp = jreq("POST", "/api/notes/%s/pup" % feed_note, {"proposals": [
        {"kind": "deadline", "text": "Schema worksheet due Thursday at noon.",
         "basis": "due today at five ten", "confidence": "high"}]})
    prop = ((resp or {}).get("created") or [{}])[0]
    status, _, kept_open = jreq("POST", "/api/pup/%s/status" % prop["id"], {"status": "kept"})
    check("pup write: keeping while the pad is OPEN queues instead of writing",
          status == 200 and (kept_open or {}).get("queued") is True
          and not (kept_open or {}).get("written"), kept_open)

    before = json.loads((data_dir / "files" / (live_fid + ".json")).read_text())["version"]

    # now let it settle to closed
    old_t = now - 60000
    set_office(lastCallbackAt=old_t, openUsers=[], drainingSince=None, closedAt=old_t)
    status, _, flushed = jreq("POST", "/api/notes/%s/pup/flush" % feed_note, {})
    n_written = len((flushed or {}).get("written") or [])
    # Earlier checks in this file also kept a proposal, so more than one may be
    # queued by now. What matters is that flushing writes them all and stops
    # cleanly, not the exact count.
    check("pup write: flush writes every queued proposal once the pad is closed",
          status == 200 and n_written >= 1
          and (flushed or {}).get("stopped") is None, flushed)

    after = json.loads((data_dir / "files" / (live_fid + ".json")).read_text())["version"]
    check("pup write: the pad gained exactly one version per written proposal",
          after == before + n_written, (before, after, n_written))

    blob = (data_dir / "files" / ("%s-v%d.docx" % (live_fid, after))).read_bytes()
    check("pup write: the new version is still a valid zip", blob[:2] == b"PK", blob[:8])
    import zipfile as _zf
    doc = _zf.ZipFile(io.BytesIO(blob)).read("word/document.xml").decode("utf-8")
    check("pup write: PUP's line is in the document, attributed",
          "Schema worksheet due Thursday at noon." in doc and "7A4BD8" in doc and "PUP " in doc, doc[-260:])
    si, li = doc.rfind("<w:sectPr"), doc.rfind("</w:p>")
    check("pup write: sectPr stays last, so the file remains valid OOXML",
          si == -1 or si > li, (si, li))

    # and it refuses again the moment the pad reopens
    set_office(lastCallbackAt=now, openUsers=["owner"], drainingSince=None, closedAt=None)
    status, _, resp2 = jreq("POST", "/api/notes/%s/pup" % feed_note, {"proposals": [
        {"kind": "deadline", "text": "Second one, should queue.",
         "basis": "due today at five ten", "confidence": "high"}]})
    p2 = ((resp2 or {}).get("created") or [{}])[0]
    jreq("POST", "/api/pup/%s/status" % p2["id"], {"status": "kept"})
    v_now = json.loads((data_dir / "files" / (live_fid + ".json")).read_text())["version"]
    check("pup write: nothing is written while the pad is open again",
          v_now == after, (after, v_now))

    # draining is not closed: the save has not landed yet
    set_office(lastCallbackAt=now, openUsers=[], drainingSince=now, closedAt=None)
    status, _, drained = jreq("POST", "/api/notes/%s/pup/flush" % feed_note, {})
    v2 = json.loads((data_dir / "files" / (live_fid + ".json")).read_text())["version"]
    check("pup write: DRAINING is refused too (DS has not finished saving)",
          v2 == after, (after, v2))


if __name__ == "__main__":
    sys.exit(main())
