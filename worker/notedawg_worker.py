#!/usr/bin/env python3
"""NoteDawg laptop worker: the deterministic half of the lecture pipeline.

Use a Python environment with faster-whisper installed. CUDA is optional;
the model loader also attempts CPU inference. PyAV handles audio decoding.
Slide sync uses pypdf, and microphone capture uses sounddevice and soundfile.

Config: ~/.notedawg/worker.json (server_url, vault_term_dir, work_dir).
Set NOTEDAWG_WORKER_TOKEN at runtime or provide the legacy local token field.
State:  ~/.notedawg/worker-state.json (seen-file hashes for docs sync)
Policy: ~/.notedawg/class-policy.json (last known per-class recording flags,
        so an offline capture can still be checked before the mic opens)

Subcommands:
  run                 (default) process pending recordings + sync slide decks
                      + build the Canvas agenda, print a JSON digest to stdout
                      (progress goes to stderr)
  record --class ID [--note NOTEID] [--stop-after SECS] [--no-live]
                      laptop-primary lecture recorder (16 kHz mono WAV).
                      Live mode is ON by default (v1.4): every ~45s the new
                      audio tail is GPU-transcribed and posted as LiveNotes.
  live-watch [--poll SECS]
                      persistent loop for iPad-originated live sessions: pull
                      unconsumed chunks, GPU-transcribe, extract LiveNotes,
                      POST notes + consumedSeq. Registered as a logon task by
                      worker/register-live-watcher.ps1 (pythonw, headless).
  test-audio FILE     transcribe one local file end to end, no server

LiveNote extraction runs on the local Ollama llama3.2 (localhost:11434) with a
deterministic regex fallback; every batch is archived as a summary line under
the configured local log directory and the model is unloaded after a session.

REST contract: docs/API-CONTRACT.md. Data shapes: web/src/types.ts.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import hashlib
import json
import os
import re
import shutil
import site
import subprocess
import tempfile
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PYTHON = sys.executable
CONFIG_PATH = Path.home() / ".notedawg" / "worker.json"
STATE_PATH = Path.home() / ".notedawg" / "worker-state.json"
POLICY_CACHE_PATH = Path.home() / ".notedawg" / "class-policy.json"
PPT2PDF = Path(__file__).resolve().parent / "ppt2pdf.ps1"

CONFIG_TEMPLATE = {
    "server_url": "http://127.0.0.1:8090",
    "vault_term_dir": str(Path.home() / "notedawg-courses"),
    "work_dir": str(Path.home() / ".notedawg" / "work").replace("\\", "/"),
}

DOC_EXTS = (".pdf", ".pptx", ".ppt")
SAMPLE_RATE = 16000


class WorkerError(Exception):
    """Operational error with a human-readable message."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def log(msg: str) -> None:
    """Progress goes to stderr so stdout stays clean for the JSON digest.
    Under pythonw sys.stderr can be None; drop the line rather than crash
    (live-watch redirects both streams to a log file first, see
    _ensure_streams)."""
    stream = sys.stderr or sys.stdout
    if stream is None:
        return
    try:
        print(msg, file=stream, flush=True)
    except (OSError, ValueError):
        pass


def fmt_ts(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------- config ----

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(CONFIG_TEMPLATE, f, indent=2)
        raise WorkerError(
            f"No config found. A template was written to {CONFIG_PATH}. "
            "Set the course folder and work folder, set NOTEDAWG_WORKER_TOKEN, and rerun."
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["token"] = os.environ.get("NOTEDAWG_WORKER_TOKEN") or cfg.get("token")
    missing = [k for k in ("server_url", "token", "vault_term_dir", "work_dir") if not cfg.get(k)]
    if missing:
        raise WorkerError(f"Config {CONFIG_PATH} is missing keys: {', '.join(missing)}")
    if cfg["token"] == "PASTE-TOKEN-HERE":
        raise WorkerError(
            f"Config {CONFIG_PATH} still has the placeholder token. "
            "Set NOTEDAWG_WORKER_TOKEN and rerun."
        )
    term_dir = Path(cfg["vault_term_dir"])
    if not term_dir.is_dir():
        raise WorkerError(f"vault_term_dir does not exist: {term_dir}")
    Path(cfg["work_dir"]).mkdir(parents=True, exist_ok=True)
    return cfg


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            log(f"WARNING: state file {STATE_PATH} unreadable, starting fresh")
    return {"files": {}}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".json.tmp")
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_PATH)


# ------------------------------------------------------------------ HTTP ----

def _send(req: urllib.request.Request, timeout: int) -> bytes:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise WorkerError(
            f"{req.get_method()} {req.selector} failed: HTTP {e.code} {detail}",
            code=e.code,
        ) from None
    except urllib.error.URLError as e:
        raise WorkerError(
            f"{req.get_method()} {req.full_url} failed: cannot reach server "
            f"({e.reason}). Is Tailscale up on this laptop and the mini?"
        ) from None
    except TimeoutError:
        # A read-phase timeout is a bare OSError, NOT a URLError, so without
        # this clause it escapes every caller's `except WorkerError` and
        # stack-traces out of urlopen instead. Two runs on 2026-09-02 died
        # this way while cmd_run already had a handler ready for it.
        raise WorkerError(
            f"{req.get_method()} {req.full_url} failed: no response within "
            f"{timeout}s. Connect and TLS succeeded, so the tailnet is up and "
            f"something is listening, but the server behind it never answered. "
            f"If ssh to the mini also hangs with no banner, the mini itself is "
            f"wedged and needs a power cycle."
        ) from None
    except OSError as e:
        raise WorkerError(
            f"{req.get_method()} {req.full_url} failed: "
            f"{type(e).__name__}: {e}"
        ) from None


def api_request(cfg: dict, method: str, path: str, body=None,
                content_type: str | None = None, timeout: int = 120) -> bytes:
    url = cfg["server_url"].rstrip("/") + path
    data = body
    if isinstance(body, (dict, list)):
        data = json.dumps(body).encode("utf-8")
        content_type = "application/json"
    headers = {"Authorization": "Bearer " + cfg["token"]}
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    return _send(req, timeout)


def api_json(cfg: dict, method: str, path: str, body=None, timeout: int = 120):
    raw = api_request(cfg, method, path, body=body, timeout=timeout)
    return json.loads(raw) if raw else None


def api_upload_file(cfg: dict, path: str, file_path: Path,
                    content_type: str, timeout: int = 600):
    """POST a large file body without loading it all into memory."""
    url = cfg["server_url"].rstrip("/") + path
    size = file_path.stat().st_size
    with open(file_path, "rb") as f:
        req = urllib.request.Request(url, data=f, method="POST")
        req.add_header("Authorization", "Bearer " + cfg["token"])
        req.add_header("Content-Type", content_type)
        req.add_header("Content-Length", str(size))
        raw = _send(req, timeout)
    return json.loads(raw) if raw else None


def api_download(cfg: dict, path: str, dest: Path, timeout: int = 600) -> None:
    url = cfg["server_url"].rstrip("/") + path
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", "Bearer " + cfg["token"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as f:
            shutil.copyfileobj(resp, f, 1024 * 1024)
    except urllib.error.HTTPError as e:
        raise WorkerError(f"GET {path} failed: HTTP {e.code}", code=e.code) from None
    except urllib.error.URLError as e:
        raise WorkerError(f"GET {path} failed: cannot reach server ({e.reason})") from None


# --------------------------------------------------------- transcription ----

def _register_nvidia_dlls() -> None:
    """ctranslate2 on Windows needs the pip-installed CUDA DLLs registered
    explicitly (nvidia-cublas-cu12 / nvidia-cudnn-cu12 wheels). Same preamble
    as the voice-inbox transcribe.py."""
    for _sp in site.getsitepackages():
        for _d in glob.glob(os.path.join(_sp, "nvidia", "*", "bin")):
            os.add_dll_directory(_d)
            os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")


def load_model():
    """Same cascade as the voice-inbox engine: GPU first, CPU as last resort."""
    _register_nvidia_dlls()
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise WorkerError(
            "faster_whisper is not importable. Install faster-whisper with "
            f"{PYTHON} -m pip install faster-whisper."
        ) from None
    for name, device, compute in [
        ("distil-large-v3", "cuda", "float16"),
        ("medium.en", "cuda", "float16"),
        ("small.en", "cpu", "int8"),
    ]:
        try:
            log(f"loading model {name} ({device}/{compute})...")
            return name, WhisperModel(name, device=device, compute_type=compute)
        except Exception as e:
            log(f"model {name} failed: {e}")
    raise WorkerError("no whisper model could be loaded")


def transcribe_file(model_bundle, audio_path: Path):
    """Transcribe one file. Returns (header, lines, duration_sec).

    Params match the voice-inbox engine. Retry rule: if the VAD pass yields
    fewer than 8 timestamped segments per minute of audio (VAD sometimes eats
    quiet lecture audio), rerun with vad_filter=False and keep the richer
    result.
    """
    model_name, model = model_bundle

    def one_pass(vad: bool):
        kwargs = dict(
            language="en",
            vad_filter=vad,
            beam_size=5,
            condition_on_previous_text=False,
        )
        if vad:
            kwargs["vad_parameters"] = {"min_silence_duration_ms": 700}
        segments, info = model.transcribe(str(audio_path), **kwargs)
        lines = [f"[{fmt_ts(s.start)}] {s.text.strip()}" for s in segments if s.text.strip()]
        return lines, info

    t0 = time.time()
    lines, info = one_pass(vad=True)
    minutes = max(info.duration / 60.0, 1.0 / 60.0)
    density = len(lines) / minutes
    if density < 8.0:
        log(f"  low segment density ({density:.1f}/min), retrying with VAD off")
        retry_lines, retry_info = one_pass(vad=False)
        if len(retry_lines) > len(lines):
            lines, info = retry_lines, retry_info
    header = (
        f"# Transcript: {audio_path.name}\n"
        f"# duration: {fmt_ts(info.duration)}\n"
        f"# model: {model_name}\n"
        f"# transcribed: {time.strftime('%Y-%m-%d')}\n\n"
    )
    log(f"  transcribed in {time.time() - t0:.0f}s "
        f"(audio {fmt_ts(info.duration)}, {len(lines)} segments)")
    return header, lines, info.duration


# ---------------------------------------------------- live notes (v1.4) ----

OLLAMA_URL = "http://localhost:11434"
OLLAMA_MODEL = "llama3.2:latest"
OLLAMA_TIMEOUT = 25
LIVE_NOTE_KINDS = ("topic", "definition", "keyword", "deadline", "date",
                   "event", "note")
LIVE_INTERVAL_SEC = 45.0   # record-mode tick; also the iPad chunk cycle length
LIVE_TAIL_LINES = 12
LIVE_TEXT_MAX = 140
LLAMA_RUNS_DIR = Path(os.environ.get("NOTEDAWG_LLM_LOG_DIR")
                      or (Path.home() / ".notedawg" / "llm-runs"))

# transcript line: "[MM:SS] text" or "[H:MM:SS] text" (fmt_ts past one hour)
TS_LINE_RE = re.compile(r"^\[(\d{1,3}):(\d{2})(?::(\d{2}))?\]\s*(.*)$")

LIVE_SYSTEM_PROMPT = (
    "You extract live lecture notes for a college student. Input: timestamped "
    "transcript lines like \"[MM:SS] text\" from one class session.\n"
    "Return ONLY this JSON shape:\n"
    "{\"notes\": [{\"t\": \"MM:SS\", \"kind\": \"topic|definition|keyword|"
    "deadline|date|event|note\", \"text\": \"...\"}]}\n"
    "Extract ONLY genuinely noteworthy items:\n"
    "- topic: an important topic or section the lecture moves into\n"
    "- definition: a term plus its meaning in plain words\n"
    "- keyword: a key technical term worth remembering\n"
    "- deadline: work due (assignment, quiz, exam, submission)\n"
    "- date: a specific date that matters\n"
    "- event: an exam, meeting, or happening that was announced\n"
    "- note: any other clearly important fact\n"
    "Rules: t is the [MM:SS] stamp of the source line. text stays under 140 "
    "characters, plain and specific, and must stand alone: a definition gives "
    "the term AND its meaning; a deadline or date says WHAT is due or happens "
    "AND when. Use ONLY what the transcript says; never invent names, dates, "
    "or facts. Small talk, filler, and admin chatter are not noteworthy. If "
    "nothing is noteworthy return {\"notes\": []}."
)


def fmt_mmss(seconds: float) -> str:
    """Total-minutes MM:SS (75:30, never 1:15:30): the exact LiveNote 't'
    format the server validates. Also used to stamp live transcript lines so
    the model can copy timestamps verbatim."""
    m, s = divmod(max(int(seconds), 0), 60)
    return f"{m:02d}:{s:02d}"


def _split_ts_line(line: str) -> tuple[int | None, str]:
    """'[MM:SS] text' -> (seconds, text); (None, line) when unstamped."""
    m = TS_LINE_RE.match(line)
    if not m:
        return None, line.strip()
    if m.group(3) is not None:
        secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    else:
        secs = int(m.group(1)) * 60 + int(m.group(2))
    return secs, m.group(4).strip()


def shift_lines(lines: list[str], offset_sec: float) -> list[str]:
    """Re-stamp transcript lines into session time: segment-relative [MM:SS]
    plus offset_sec, in total-minutes MM:SS form."""
    out = []
    for line in lines:
        secs, text = _split_ts_line(line)
        if secs is None:
            out.append(line)
        else:
            out.append(f"[{fmt_mmss(secs + offset_sec)}] {text}")
    return out


def _normalize_note_t(t, default: str) -> str:
    """Model-emitted t -> server-valid MM:SS, or the batch default."""
    if not isinstance(t, str):
        return default
    parts = t.strip().strip("[]").split(":")
    try:
        if len(parts) == 3:
            secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        elif len(parts) == 2:
            secs = int(parts[0]) * 60 + int(parts[1])
        else:
            return default
    except ValueError:
        return default
    return fmt_mmss(secs) if secs >= 0 else default


def _validate_live_notes(payload, default_t: str) -> list[dict] | None:
    """Strict validation of the model's JSON. Returns None when the payload
    shape itself is wrong (caller falls back to regex); otherwise a clean
    LiveNote list: malformed items discarded, kinds clamped to the enum,
    text collapsed and cut to 140 chars, t normalized to MM:SS."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("notes")
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        text = " ".join(text.split())[:LIVE_TEXT_MAX].strip()
        kind = item.get("kind")
        kind = kind.strip().lower() if isinstance(kind, str) else ""
        if kind not in LIVE_NOTE_KINDS:
            kind = "note"  # clamp: the text is still worth keeping
        out.append({
            "t": _normalize_note_t(item.get("t"), default_t),
            "kind": kind,
            "text": text,
        })
    return out


# Deterministic fallback patterns (Ollama down, timed out, or returned junk).
DEADLINE_RE = re.compile(
    r"\b(due|deadline|exam|quiz|test|assignment|submit|turn(?:ing)?\s+in)\b",
    re.IGNORECASE)
_MONTHS = ("january|february|march|april|may|june|july|august|september|"
           "october|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|"
           "oct|nov|dec")
DATE_RE = re.compile(
    r"\b(?:%s)\.?\s+\d{1,2}(?:st|nd|rd|th)?\b"
    r"|\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"
    r"|\b(?:next|this)\s+(?:monday|tuesday|wednesday|thursday|friday|"
    r"saturday|sunday)\b"
    r"|\btomorrow\b" % _MONTHS, re.IGNORECASE)
DEFINITION_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9-]*(?:\s+[A-Za-z0-9-]+){0,3})\s+(?:is|means|refers to)\s+\S")
_DEF_SKIP = {"it", "this", "that", "there", "the", "he", "she", "they", "we",
             "i", "so", "now", "what", "which", "who", "everyone", "today"}


def regex_live_notes(lines: list[str]) -> list[dict]:
    """Fallback extraction: deadline keywords, explicit dates, and
    'Term is/means/refers to' definitions. Misses topics/keywords by design;
    better sparse-and-true than clever-and-wrong without the model."""
    notes = []
    for line in lines:
        secs, text = _split_ts_line(line)
        if not text:
            continue
        t = fmt_mmss(secs or 0)
        clipped = text[:LIVE_TEXT_MAX].strip()
        if DEADLINE_RE.search(text):
            notes.append({"t": t, "kind": "deadline", "text": clipped})
        elif DATE_RE.search(text):
            notes.append({"t": t, "kind": "date", "text": clipped})
        else:
            m = DEFINITION_RE.search(text)
            if m and m.group(1).split()[0].lower() not in _DEF_SKIP:
                notes.append({"t": t, "kind": "definition", "text": clipped})
    return notes


OLLAMA_EXE = os.path.expanduser(
    r"~\AppData\Local\Programs\Ollama\ollama.exe")
_OLLAMA_START_TRIED = False


def _ollama_alive(timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=timeout):
            return True
    except Exception:
        return False


def ensure_ollama() -> bool:
    """Bring the local model up if it is not already.

    Tried once per process. Pat's laptop deliberately autostarts as little as
    possible, and this worker already unloads the model when a session ends, so
    starting on demand is the right shape rather than adding another
    always-running service.
    """
    global _OLLAMA_START_TRIED
    if _ollama_alive():
        return True
    if _OLLAMA_START_TRIED:
        return False
    _OLLAMA_START_TRIED = True
    if not os.path.exists(OLLAMA_EXE):
        log(f"ollama not installed at {OLLAMA_EXE}; live notes will be degraded")
        return False
    try:
        log("ollama not running; starting it")
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen([OLLAMA_EXE, "serve"],
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         creationflags=creation)
    except Exception as e:
        log(f"could not start ollama: {e}")
        return False
    # It takes a couple of seconds to bind. Poll rather than sleep a fixed
    # amount, so a fast start is not punished with a stall mid-lecture.
    for _ in range(20):
        time.sleep(1)
        if _ollama_alive(timeout=2.0):
            log("ollama: up")
            return True
    log("ollama did not come up in 20s; live notes will be degraded")
    return False


def _ollama_chat(user_content: str) -> dict:
    payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2},
        "messages": [
            {"role": "system", "content": LIVE_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }
    req = urllib.request.Request(
        OLLAMA_URL + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def unload_llm() -> None:
    """Free llama3.2's VRAM once a live session ends (vault rule: unload the
    local model after bounded subagent work). Best effort, never raises."""
    try:
        req = urllib.request.Request(
            OLLAMA_URL + "/api/generate",
            data=json.dumps({"model": OLLAMA_MODEL,
                             "keep_alive": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        log("ollama: model unloaded")
    except Exception as e:
        log(f"ollama unload skipped: {e}")


def _archive_llama_batch(prompt: str, line_count: int, notes: list,
                         engine: str) -> None:
    """Vault rule 9: every local-Llama batch leaves a dated audit line under
    System/Local Llama Runs/. Counts plus the extracted notes only; the raw
    transcript never lands here. Best effort, never raises."""
    try:
        LLAMA_RUNS_DIR.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d")
        path = LLAMA_RUNS_DIR / f"notedawg-live-{day}.md"
        if not path.exists():
            path.write_text(
                f"# NoteDawg live extraction runs - {day}\n\n"
                f"Batches sent to the local Ollama model ({OLLAMA_MODEL}) by "
                "the NoteDawg live-notes engine (worker/notedawg_worker.py). "
                "One line per batch: time, engine (ollama or regex-fallback), "
                "prompt sha256 prefix, transcript lines in, notes out. Raw "
                "transcripts stay in the course folders and are never copied "
                "here.\n\n",
                encoding="utf-8",
            )
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        notes_json = json.dumps(notes, ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"- {time.strftime('%H:%M:%S')} [{engine}] "
                    f"prompt sha256:{digest} | lines in: {line_count} | "
                    f"notes out: {len(notes)} | {notes_json}\n")
    except Exception as e:
        log(f"llama run archive failed (non-fatal): {e}")


_DEGRADED_WARNED = False


def _degraded_warned() -> bool:
    """True after the first degraded-mode warning, so the notice appears once
    per session instead of once per 45-second chunk."""
    global _DEGRADED_WARNED
    if _DEGRADED_WARNED:
        return True
    _DEGRADED_WARNED = True
    return False


PUP_PROMPT_FILE = Path(__file__).with_name("pup_prompt.md")
_PUP_PROMPT_CACHE = None


def pup_system_prompt() -> str:
    """PUP's instructions live in pup_prompt.md, not in this file.

    The prompt IS the product here: how restrained PUP is, what earns an
    interjection, and what it must never invent. Keeping it as a document means
    tuning PUP's judgement is an edit, not a deploy, and the reasoning stays
    readable next to the rules.
    """
    global _PUP_PROMPT_CACHE
    if _PUP_PROMPT_CACHE is None:
        try:
            _PUP_PROMPT_CACHE = PUP_PROMPT_FILE.read_text(encoding="utf-8")
        except Exception as e:
            log(f"pup prompt unreadable ({e}); PUP disabled this run")
            _PUP_PROMPT_CACHE = ""
    return _PUP_PROMPT_CACHE


_BASIS_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "so", "is", "are", "was", "were",
    "be", "been", "to", "of", "in", "on", "at", "it", "its", "that", "this",
    "you", "your", "we", "our", "they", "them", "for", "with", "as", "if",
    "not", "just", "very", "really", "okay", "like", "yeah",
}


def basis_is_grounded(basis: str, transcript: str, threshold: float = 0.7) -> bool:
    """Did PUP hear this, or make it up?

    An exact substring match is the obvious test and it is too strict: a small
    model paraphrases while quoting, so exactness rejects real quotes and PUP
    goes silent. Word overlap keeps the property that matters. A fabricated
    quote shares few content words with the transcript; a reworded real one
    shares nearly all of them.

    Stopwords are excluded so a basis of pure filler cannot pass on "the" and
    "is" alone, and a basis with no content words at all is refused outright.
    """
    low = transcript.lower()
    if basis.lower() in low:
        return True                      # exact: nothing to argue about
    words = [w.strip(".,!?;:'\"()[]") for w in basis.lower().split()]
    content = [w for w in words if len(w) > 3 and w not in _BASIS_STOPWORDS]
    if not content:
        return False                     # all filler proves nothing
    def said(word):
        if word in low:
            return True
        # Bridge ordinary endings: layer/layering, control/controls. Five
        # characters is short enough to catch inflections and long enough that
        # an invented term still fails, since it shares no prefix either.
        return len(word) >= 5 and word[:5] in low

    hits = sum(1 for w in content if said(w))
    return (hits / len(content)) >= threshold


# Words a fourth-year CIS student does not need defined. Drawn from what PUP
# actually produced in its first lecture: "a scale", "behind the scene",
# "a job posting", "drive someone over". The test is not "is this word common"
# but "would a senior undergraduate look this up", and these would not be.
PUP_ORDINARY = {
    "scale", "context", "verification", "outcome", "output", "posting", "job",
    "document", "table", "scene", "student", "class", "course", "lecture",
    "professor", "question", "answer", "example", "project", "team", "group",
    "meeting", "paper", "essay", "grade", "test", "quiz", "exam", "week",
    "semester", "person", "people", "company", "business", "product", "service",
    "customer", "user", "manager", "employee", "decision", "process", "system",
    "problem", "solution", "idea", "point", "thing", "way", "time", "work",
    "one", "two", "three", "drive", "over", "behind", "final", "personal",
    "important", "responsibility", "opportunity", "situation", "scenario",
}

# Phrases that mark a restatement of the lecture rather than a response to it.
PUP_RESTATEMENT = (
    "the professor", "the instructor", "the lecturer", "this lecture",
    "the lecture", "the course will", "the class will", "in this class",
    "is discussing", "is explaining", "is talking about", "is emphasizing",
    "is emphasising", "the speaker",
)

# Rolling budget per live session, keyed by liveId. A lecture should produce
# single digits; see pup_prompt.md.
PUP_SESSION_BUDGET = 12
_PUP_SPENT: dict = {}


def pup_budget_left(session_key: str) -> int:
    return max(0, PUP_SESSION_BUDGET - _PUP_SPENT.get(session_key, 0))


def pup_spend(session_key: str, n: int) -> None:
    _PUP_SPENT[session_key] = _PUP_SPENT.get(session_key, 0) + n


def pup_is_worth_saying(item: dict) -> bool:
    """Would this earn an interruption during a lecture?

    Deliberately strict about definitions, which is where the model over-fires
    by a wide margin, and permissive about deadlines, which is where it
    under-fires and where being wrong costs the most.
    """
    text = (item.get("text") or "").strip()
    low = text.lower()
    if len(text) < 12:
        return False

    # A restatement is never worth saying: the transcript already exists.
    if any(m in low for m in PUP_RESTATEMENT):
        return False

    kind = item.get("kind")

    # Deadlines are the highest-value kind and the rarest. Let them through on
    # a much lower bar than anything else.
    if kind == "deadline":
        return True

    if kind == "definition":
        # The subject of the definition is the first few words: "X is ...",
        # "X refers to ...", "To 'X' means ...".
        #
        # TWO copies on purpose. The ordinary-word test does not care about
        # case, but the acronym test cares about nothing else, and reading it
        # off the lowercased string made it dead code that rejected exactly the
        # definitions worth keeping (ATT&CK, MITRE, and every other acronym).
        head_raw = text
        head_low = low
        for marker in (" is ", " refers to ", " means ", " are "):
            if marker in head_low:
                cut = head_low.index(marker)
                head_low = head_low[:cut]
                head_raw = text[:cut]
                break
        words = {w.strip("\"'.,()[]") for w in head_low.split()}
        if words & PUP_ORDINARY:
            return False
        # An acronym or a proper noun in the subject is a good signal that this
        # is real course vocabulary rather than a plain English phrase.
        tokens = [w.strip("\"'.,()[]") for w in head_raw.split() if w.strip()]
        has_acronym = any(len(w) >= 2 and w.isupper() for w in tokens)
        has_proper = any(w[:1].isupper() for w in tokens[1:])
        if not (has_acronym or has_proper):
            return False

    return True


PUP_NOTES_PROMPT_FILE = Path(__file__).with_name("pup_notes_prompt.md")
_PUP_NOTES_PROMPT = None


def pup_notes_prompt() -> str:
    global _PUP_NOTES_PROMPT
    if _PUP_NOTES_PROMPT is None:
        try:
            _PUP_NOTES_PROMPT = PUP_NOTES_PROMPT_FILE.read_text(encoding="utf-8")
        except Exception as e:
            log(f"pup notes prompt unreadable ({e}); note taking disabled")
            _PUP_NOTES_PROMPT = ""
    return _PUP_NOTES_PROMPT


def pup_shared_get(cfg: dict, note_id: str) -> dict:
    url = cfg["server_url"].rstrip("/") + f"/api/notes/{note_id}/shared"
    req = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + cfg["token"]})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log(f"pup shared read failed: {e}")
        return {"blocks": []}


def pup_shared_apply(cfg: dict, note_id: str, ops: list) -> bool:
    """Send block operations. A 403 means PUP is not allowed here, which is a
    normal answer from the policy layer, not a fault."""
    if not ops:
        return True
    url = cfg["server_url"].rstrip("/") + f"/api/notes/{note_id}/shared"
    body = json.dumps({"by": "pup", "ops": ops}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg["token"]})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return True
    except urllib.error.HTTPError as e:
        if e.code == 403:
            log("pup: note taking not allowed for this class")
        else:
            log(f"pup shared write failed: {e}")
    except Exception as e:
        log(f"pup shared write failed: {e}")
    return False


def _notes_context(doc: dict, limit: int = 40) -> str:
    """The notes PUP has already written, so it does not repeat itself. Only
    PUP's own blocks and the recent tail: the whole document would crowd out
    the transcript in a small model's context."""
    out = []
    for b in (doc.get("blocks") or [])[-limit:]:
        text = (b.get("text") or "").strip()
        if not text:
            continue
        out.append(("## " if b.get("kind") == "heading" else "- ") + text)
    return "\n".join(out)


def pup_take_notes(cfg: dict, note_id: str, lines: list, class_name: str) -> int:
    """Write the shared notes for one chunk. Returns how many blocks landed.

    Never raises. A failure here must not touch the live-notes path, which is
    what Pat actually depends on during a lecture.
    """
    prompt = pup_notes_prompt()
    if not prompt or not lines:
        return 0
    if not ensure_ollama():
        return 0

    doc = pup_shared_get(cfg, note_id)
    transcript = "\n".join(lines)
    user = (f"Course: {class_name}\n\nNotes so far:\n{_notes_context(doc)}\n\n"
            f"Transcript:\n{transcript}")
    try:
        payload = {
            "model": OLLAMA_MODEL,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.2},
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": user},
            ],
        }
        req = urllib.request.Request(
            OLLAMA_URL + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        parsed = json.loads((raw.get("message") or {}).get("content") or "")
    except Exception as e:
        log(f"pup note taking failed ({e}); wrote nothing this chunk")
        return 0

    existing = {(b.get("text") or "").strip().lower()
                for b in (doc.get("blocks") or [])}
    ops = []
    for item in (parsed.get("ops") or [])[:8]:
        if not isinstance(item, dict) or item.get("op") != "append":
            continue
        text = str(item.get("text") or "").strip()
        if len(text) < 8 or len(text) > 600:
            continue
        if text.lower() in existing:
            continue                      # already written, do not repeat
        if any(m in text.lower() for m in PUP_RESTATEMENT):
            continue                      # meta about the lecture, not notes
        basis = str(item.get("basis") or "").strip()
        if basis and not basis_is_grounded(basis, transcript):
            log("pup notes: dropped a block whose basis was not in the transcript")
            continue
        kind = item.get("kind")
        ops.append({
            "op": "append",
            "kind": kind if kind in ("heading", "note", "definition", "deadline",
                                     "question", "action", "quote") else "note",
            "text": text,
            "basis": basis[:400] or None,
            "t": (lines[0].split("]")[0].lstrip("[")
                  if lines and lines[0].startswith("[") else None),
        })
        existing.add(text.lower())

    if ops and pup_shared_apply(cfg, note_id, ops):
        return len(ops)
    return 0


def pup_propose(lines: list[str], class_name: str) -> list[dict]:
    """Transcript lines -> PUP proposals. Never raises, never guesses.

    Returns [] on any doubt. Saying nothing is the correct output most of the
    time, so every failure mode here collapses to silence rather than to a
    plausible-looking interjection during a lecture.
    """
    prompt = pup_system_prompt()
    if not prompt or not lines:
        return []
    if not ensure_ollama():
        return []
    transcript = "\n".join(lines)
    user = f"Course: {class_name}\nTranscript:\n{transcript}"
    try:
        payload = {
            "model": OLLAMA_MODEL,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": user},
            ],
        }
        req = urllib.request.Request(
            OLLAMA_URL + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = (raw.get("message") or {}).get("content") or ""
        parsed = json.loads(content)
    except Exception as e:
        log(f"pup extraction failed ({e}); proposing nothing")
        return []

    out = []
    for item in (parsed.get("proposals") or [])[:3]:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text or len(text) > 400:
            continue
        basis = str(item.get("basis") or "").strip()
        # The basis must be grounded in what was actually said. This is the one
        # check that catches the model inventing a lecture that did not happen,
        # and a proposal that cannot point at its own trigger is not worth
        # interrupting a lecture for.
        if not basis or not basis_is_grounded(basis, transcript):
            log("pup: dropped a proposal whose basis was not in the transcript")
            continue
        kind = item.get("kind")
        if kind not in ("definition", "answer", "connection", "deadline", "correction"):
            kind = "connection"
        conf = item.get("confidence")
        candidate = {
            "kind": kind,
            "text": text,
            "basis": basis[:400],
            "t": (lines[0].split("]")[0].lstrip("[") if lines[0].startswith("[") else None),
            "confidence": conf if conf in ("high", "medium", "low") else "medium",
        }
        if not pup_is_worth_saying(candidate):
            log(f"pup: filtered a low-value {kind} ({text[:50]}...)")
            continue
        out.append(candidate)
    return out


def pup_post(cfg: dict, note_id: str, proposals: list[dict]) -> None:
    """Send proposals to the server. A 403 means PUP is not allowed for that
    class, which is a normal outcome and not an error: the server is the
    authority on policy, never this worker."""
    if not proposals:
        return
    url = cfg["server_url"].rstrip("/") + f"/api/notes/{note_id}/pup"
    body = json.dumps({"proposals": proposals}).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg["token"]})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        log(f"pup: posted {len(proposals)} proposal(s)")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            log("pup: not enabled for this class, proposals discarded")
        else:
            log(f"pup post failed: {e}")
    except Exception as e:
        log(f"pup post failed: {e}")


def extract_live_notes(lines: list[str], class_name: str) -> list[dict]:
    """New transcript lines ('[MM:SS] text', session-time stamps) -> LiveNote
    dicts. Primary engine: local Ollama llama3.2 bounded JSON extraction;
    fallback: deterministic regex when Ollama is down, times out, or returns
    an invalid shape. Never raises."""
    lines = [ln for ln in lines if ln and ln.strip()]
    if not lines:
        return []
    first_secs, _ = _split_ts_line(lines[0])
    default_t = fmt_mmss(first_secs or 0)
    user_content = f"Class: {class_name}\nTranscript lines:\n" + "\n".join(lines)
    notes = None
    engine = "ollama"
    if ensure_ollama():
        try:
            resp = _ollama_chat(user_content)
            content = (resp.get("message") or {}).get("content") or ""
            notes = _validate_live_notes(json.loads(content), default_t)
        except Exception as e:
            log(f"ollama extraction failed ({e}); using regex fallback")
    else:
        log("ollama unavailable; using regex fallback")
    if notes is None:
        engine = "regex-fallback"
        notes = regex_live_notes(lines)
        # A silent empty feed is indistinguishable from a quiet lecture, which
        # can leave a session with no notes or indication of degraded mode.
        if not notes and not _degraded_warned():
            notes = [{
                "t": default_t,
                "kind": "topic",
                "text": ("Live notes are running degraded: the local model is not "
                         "responding, so only simple pattern matching is active. "
                         "The lecture is still being recorded and full notes are "
                         "written after class."),
            }]
    # hash the FULL prompt (system + user) so prompt revisions show in the audit
    _archive_llama_batch(LIVE_SYSTEM_PROMPT + "\n" + user_content,
                         len(lines), notes, engine)
    return notes


def _dedupe_fresh(notes: list[dict], sent: set) -> list[dict]:
    """Session-level client-side dedupe (the server dedupes too; this just
    avoids re-sending): normalized text, matching the server's rule."""
    fresh = []
    for n in notes:
        key = " ".join(n["text"].lower().split())
        if key in sent:
            continue
        sent.add(key)
        fresh.append(n)
    return fresh


class LiveNotesThread(threading.Thread):
    """Background live-notes engine for `record`: the recording loop feeds it
    raw audio blocks; every ~45s it writes the new tail to a temp WAV,
    GPU-transcribes it, extracts LiveNotes, and POSTs them with consumedSeq 0
    (laptop sessions never upload chunks). All work happens off the recording
    thread and every failure is logged and swallowed: live notes NEVER
    interrupt the recording."""

    def __init__(self, cfg: dict, live_id: str, class_name: str,
                 work_dir: Path):
        super().__init__(name="live-notes", daemon=True)
        self.cfg = cfg
        self.live_id = live_id
        self.class_name = class_name
        self.work_dir = work_dir
        self.used_llm = False
        self._blocks: list = []
        self._frames = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._consumed_sec = 0.0
        self._tail: list[str] = []
        self._sent: set = set()
        self._model_bundle = None

    def add(self, block) -> None:
        """Called from the recording loop with each captured block."""
        with self._lock:
            self._blocks.append(block.copy())
            self._frames += len(block)

    def begin_stop(self) -> None:
        """Kick off the final tick; returns immediately (recording thread can
        get on with the full upload while the last segment transcribes)."""
        self._stop.set()

    def finish(self, timeout: float = 240.0) -> None:
        self.begin_stop()
        self.join(timeout=timeout)
        if self.is_alive():
            log("live notes: final segment still running; abandoned (daemon)")

    def run(self) -> None:
        while True:
            stopping = self._stop.wait(LIVE_INTERVAL_SEC)
            try:
                self._tick(final=stopping)
            except Exception as e:
                log(f"live notes tick failed (recording unaffected): {e}")
            if stopping:
                return

    def _take_segment(self, final: bool):
        with self._lock:
            # Below ~5s of new audio (2s on the final tick) is not worth a
            # transcription pass; leave it to accumulate.
            min_frames = SAMPLE_RATE * (2 if final else 5)
            if self._frames < min_frames:
                return None, 0
            blocks, self._blocks = self._blocks, []
            frames, self._frames = self._frames, 0
        return blocks, frames

    def _tick(self, final: bool) -> None:
        blocks, frames = self._take_segment(final)
        if not blocks:
            return
        import soundfile as sf  # already imported by cmd_record
        seg_path = self.work_dir / f"live-seg-{self.live_id[:8]}.wav"
        with sf.SoundFile(str(seg_path), mode="w", samplerate=SAMPLE_RATE,
                          channels=1, subtype="PCM_16") as seg:
            for block in blocks:
                seg.write(block)
        try:
            if self._model_bundle is None:
                self._model_bundle = load_model()
            _header, lines, _dur = transcribe_file(self._model_bundle, seg_path)
        finally:
            try:
                seg_path.unlink()
            except OSError:
                pass
        offset = self._consumed_sec
        # advance by exact captured frames, not the decoder's duration guess
        self._consumed_sec += frames / SAMPLE_RATE
        shifted = shift_lines(lines, offset)
        if not shifted:
            return
        self.used_llm = True
        fresh = _dedupe_fresh(extract_live_notes(shifted, self.class_name),
                              self._sent)
        self._tail = (self._tail + shifted)[-LIVE_TAIL_LINES:]
        api_json(self.cfg, "POST", f"/api/live/{self.live_id}/notes",
                 body={"notes": fresh, "transcriptTail": self._tail,
                       "consumedSeq": 0}, timeout=30)
        log(f"live notes: +{len(fresh)} note(s), session at "
            f"{fmt_mmss(self._consumed_sec)}")


def _live_teardown(cfg: dict, engine, live_id: str | None) -> None:
    """Post-recording live cleanup. Every step best effort: contract order is
    full upload first (caller), then live stop, then model unload."""
    if engine is not None:
        try:
            engine.finish()
        except Exception as e:
            log(f"live notes final flush failed: {e}")
    if live_id:
        try:
            api_json(cfg, "POST", f"/api/live/{live_id}/stop", timeout=30)
            log(f"live session {live_id[:8]} stopped")
        except Exception as e:
            log(f"live stop failed (server purges stale chunks on its own): {e}")
    if engine is not None and engine.used_llm:
        unload_llm()


# ------------------------------------------------------------ run: audio ----

MIME_EXT = {
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "m4a",
    "audio/webm": "webm",
    "video/mp4": "mp4",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}


def ext_for_mime(mime: str) -> str:
    mime = (mime or "").split(";")[0].strip().lower()
    if mime in MIME_EXT:
        return MIME_EXT[mime]
    sub = mime.split("/")[-1]
    return sub if sub else "bin"


def write_vault_transcript(cfg: dict, rec: dict, cls: dict, lines: list[str],
                           duration_sec: float) -> Path:
    date_str = _dt.datetime.fromtimestamp(rec["startedAt"] / 1000).strftime("%Y-%m-%d")
    folder = (Path(cfg["vault_term_dir"]) / cls["vaultFolder"] / "notes" / "transcripts")
    folder.mkdir(parents=True, exist_ok=True)
    fname = f"{date_str} {rec['classId']} {rec['id'][:8]}.md"
    path = folder / fname
    frontmatter = (
        "---\n"
        f"date: {date_str}\n"
        f"class: {cls['name']}\n"
        f"duration: {fmt_ts(duration_sec)}\n"
        f"source: {rec.get('source', 'ipad')}\n"
        "---\n\n"
        f"# Lecture transcript - {cls['name']} - {date_str}\n\n"
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(frontmatter + "\n".join(lines) + "\n")
    return path


def process_recordings(cfg: dict, classes_by_id: dict, digest: dict) -> None:
    pending = api_json(cfg, "GET", "/api/worker/pending") or {}
    recs = [r for r in pending.get("recordings", []) if r.get("status") == "uploaded"]
    if not recs:
        log("no pending recordings")
        return
    log(f"{len(recs)} pending recording(s)")
    model_bundle = None
    work_dir = Path(cfg["work_dir"])
    for rec in recs:
        rec_id = rec["id"]
        cls = classes_by_id.get(rec["classId"])
        try:
            if cls is None:
                raise WorkerError(f"unknown classId {rec['classId']!r} on the server")
            if model_bundle is None:
                model_bundle = load_model()
            ext = ext_for_mime(rec.get("mime", ""))
            audio_path = work_dir / f"{rec_id}.{ext}"
            log(f"[{rec_id[:8]}] downloading audio ({rec.get('mime')})")
            api_download(cfg, f"/api/recordings/{rec_id}", audio_path)
            log(f"[{rec_id[:8]}] transcribing")
            header, lines, duration = transcribe_file(model_bundle, audio_path)
            duration_sec = rec.get("durationSec") or duration
            vault_path = write_vault_transcript(cfg, rec, cls, lines, duration_sec)
            log(f"[{rec_id[:8]}] vault copy: {vault_path}")
            transcript_text = header + "\n".join(lines) + "\n"
            api_request(
                cfg, "POST", f"/api/recordings/{rec_id}/transcript",
                body=transcript_text.encode("utf-8"),
                content_type="text/plain; charset=utf-8",
            )
            # Audio blobs stay on the mini: tap-to-replay in the app streams
            # them back (a semester of lectures is a few GB against 23 free).
            # DELETE /api/recordings/<id>/blob remains available for manual
            # cleanup if disk pressure ever shows up in the health digest.
            log(f"[{rec_id[:8]}] transcript posted, blob kept for replay")
            try:
                audio_path.unlink()
            except OSError:
                pass
            item = {
                "recId": rec_id,
                "classId": rec["classId"],
                "transcriptVaultPath": str(vault_path),
            }
            digest["transcribed"].append(item)
            digest["style_notes_needed"].append({**item, "durationSec": duration_sec})
        except Exception as e:
            msg = f"recording {rec_id}: {e}"
            log("FAILED: " + msg)
            digest["failures"].append(msg)
            try:
                api_json(cfg, "POST", f"/api/recordings/{rec_id}/status",
                         body={"status": "failed"})
            except Exception:
                pass


# ------------------------------------------------------------- run: docs ----

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def convert_ppt_to_pdf(src: Path, out_pdf: Path) -> None:
    if not PPT2PDF.exists():
        raise WorkerError(f"ppt2pdf.ps1 not found at {PPT2PDF}")
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(PPT2PDF),
        "-InputFile", str(src), "-OutputFile", str(out_pdf),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0 or not out_pdf.exists():
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise WorkerError(f"PowerPoint conversion failed for {src.name}: {detail}")


def sync_docs(cfg: dict, classes: list[dict], digest: dict) -> None:
    try:
        from pypdf import PdfReader
    except ImportError:
        digest["failures"].append(
            "docs sync skipped: pypdf is not installed for the 3.13 "
            f"interpreter. Run: {PYTHON} -m pip install pypdf"
        )
        return
    state = load_state()
    seen = state.setdefault("files", {})
    term_dir = Path(cfg["vault_term_dir"])
    work_dir = Path(cfg["work_dir"])
    for cls in classes:
        files_dir = term_dir / cls["vaultFolder"] / "files"
        if not files_dir.is_dir():
            continue
        for src in sorted(files_dir.rglob("*")):
            if not src.is_file() or src.suffix.lower() not in DOC_EXTS:
                continue
            if src.name.startswith("~$"):  # Office lock files
                continue
            key = str(src.resolve())
            try:
                digest_hash = sha256_file(src)
            except OSError as e:
                digest["failures"].append(f"doc unreadable {src.name}: {e}")
                continue
            if seen.get(key, {}).get("sha256") == digest_hash:
                continue
            try:
                if src.suffix.lower() in (".pptx", ".ppt"):
                    pdf_path = work_dir / "converted" / (src.stem + ".pdf")
                    log(f"converting {src.name} -> PDF")
                    convert_ppt_to_pdf(src, pdf_path)
                else:
                    pdf_path = src
                pages = len(PdfReader(str(pdf_path)).pages)
                # Per-page sizes are extracted by the PWA at import time
                # (API-CONTRACT.md); the server only needs the page count.
                name = src.stem + ".pdf" if pdf_path is not src else src.name
                query = urllib.parse.urlencode({"name": name, "pages": pages})
                log(f"uploading {name} ({pages} pages) to class {cls['id']}")
                api_upload_file(
                    cfg, f"/api/classes/{cls['id']}/docs?{query}",
                    pdf_path, "application/pdf",
                )
                seen[key] = {
                    "sha256": digest_hash,
                    "uploadedAs": name,
                    "classId": cls["id"],
                    "at": _dt.datetime.now().isoformat(timespec="seconds"),
                }
                save_state(state)
                digest["docs_uploaded"].append(
                    {"classId": cls["id"], "name": name, "pages": pages}
                )
            except Exception as e:
                digest["failures"].append(f"doc {src.name}: {e}")
                log(f"FAILED doc {src.name}: {e}")


# ---------------------------------------------------- run: canvas agenda ----

CANVAS_CONFIG_PATH = Path(os.environ.get("NOTEDAWG_CANVAS_CONFIG")
                          or (Path.home() / ".notedawg" / "canvas.json"))
CANVAS_HOST = os.environ.get("NOTEDAWG_CANVAS_HOST", "").strip().lower()
AGENDA_BATCH = 200
AGENDA_EVENT_DAYS = 60
EXAM_WORDS = ("exam", "test", "midterm", "final")


def _eastern_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception as e:
        raise WorkerError(
            f"America/New_York tz data unavailable ({e}). "
            f"Run: {PYTHON} -m pip install tzdata"
        ) from None


def load_canvas_config() -> dict:
    if not CANVAS_CONFIG_PATH.exists():
        raise WorkerError(f"no Canvas config at {CANVAS_CONFIG_PATH}")
    with open(CANVAS_CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("base_url") or not cfg.get("token"):
        raise WorkerError(f"Canvas config {CANVAS_CONFIG_PATH} needs base_url and token")
    origin = urllib.parse.urlparse(cfg["base_url"])
    if origin.scheme != "https" or origin.hostname != CANVAS_HOST:
        raise WorkerError(
            f"Canvas base_url must use HTTPS on {CANVAS_HOST!r}; refusing"
        )
    return cfg


def _link_next(link_header: str) -> str | None:
    """Return the rel="next" URL from a Canvas Link header, if any."""
    for part in (link_header or "").split(","):
        segs = part.split(";")
        if len(segs) < 2:
            continue
        if any(seg.strip() == 'rel="next"' for seg in segs[1:]):
            return segs[0].strip().strip("<>")
    return None


def canvas_get_all(token: str, url: str, timeout: int = 60) -> list:
    """GET a paginated Canvas collection, following Link rel=next pages.
    Check each pagination URL against the configured HTTPS host."""
    out: list = []
    while url:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != CANVAS_HOST:
            raise WorkerError(
                f"refusing to send the Canvas token to {parsed.hostname!r}"
            )
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                page = json.loads(resp.read().decode("utf-8"))
                link = resp.headers.get("Link", "")
        except urllib.error.HTTPError as e:
            raise WorkerError(f"GET {parsed.path} failed: HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise WorkerError(
                f"GET {parsed.path} failed: cannot reach {CANVAS_HOST} ({e.reason})"
            ) from None
        except TimeoutError:
            # Same shape as the _send fix from 2026-09-02: a read-phase timeout
            # is a bare OSError, not a URLError, so without this clause it
            # escapes build_canvas_items' `except WorkerError` and kills the
            # whole run before cmd_run can print its digest (hit 2026-09-10).
            raise WorkerError(
                f"GET {parsed.path} failed: {CANVAS_HOST} accepted the "
                f"connection but sent no complete response within {timeout}s"
            ) from None
        except json.JSONDecodeError:
            raise WorkerError(f"GET {parsed.path}: response is not JSON") from None
        if isinstance(page, list):
            out.extend(page)
        url = _link_next(link)
    return out


def _agenda_kind(assignment: dict) -> str:
    """Contract heuristics: quiz beats exam beats plain assignment."""
    name = (assignment.get("name") or "").lower()
    if assignment.get("is_quiz_assignment") or "quiz" in name:
        return "quiz"
    if any(w in name for w in EXAM_WORDS):
        return "exam"
    return "assignment"


def _et_date_time(iso_utc: str, tz) -> tuple[str, str]:
    """Canvas ISO-8601 UTC timestamp -> ET ('YYYY-MM-DD', 'HH:MM')."""
    d = _dt.datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(tz)
    return d.strftime("%Y-%m-%d"), d.strftime("%H:%M")


def build_canvas_items(canvas_cfg: dict, cls: dict, tz, digest: dict) -> list[dict]:
    """AgendaItems for one class: every assignment with a due date, plus
    calendar events over the next 60 days. Each feed fails independently."""
    base = canvas_cfg["base_url"].rstrip("/")
    token = canvas_cfg["token"]
    course_id = cls["canvasCourseId"]
    items: list[dict] = []
    today = _dt.datetime.now(tz).date()

    try:
        assignments = canvas_get_all(
            token,
            f"{base}/api/v1/courses/{course_id}/assignments"
            "?per_page=100&order_by=due_at&include[]=submission",
        )
        for a in assignments:
            due = a.get("due_at")
            if not due:
                continue  # contract: skip items with no due date
            date_str, time_str = _et_date_time(due, tz)
            # Auto-complete: Canvas knows the user's submission state. Anything
            # already submitted / graded / under review starts checked off;
            # the carry-forward below can only ADD done, never clear it.
            sub = a.get("submission") or {}
            submitted = sub.get("workflow_state") in (
                "submitted", "graded", "pending_review"
            )
            items.append({
                "id": f"canvas-a{a['id']}",
                "date": date_str,
                "time": time_str,
                "classId": cls["id"],
                "title": a.get("name") or "Untitled assignment",
                "kind": _agenda_kind(a),
                "points": a.get("points_possible"),
                "url": a.get("html_url"),
                "source": "canvas",
                "done": submitted,
            })
    except (WorkerError, KeyError, ValueError, TypeError) as e:
        digest["failures"].append(f"canvas assignments {cls['id']}: {e}")
        log(f"FAILED canvas assignments {cls['id']}: {e}")

    try:
        qs = urllib.parse.urlencode({
            "type": "event",
            "context_codes[]": f"course_{course_id}",
            "start_date": today.strftime("%Y-%m-%d"),
            "end_date": (today + _dt.timedelta(days=AGENDA_EVENT_DAYS)
                         ).strftime("%Y-%m-%d"),
            "per_page": 100,
        })
        events = canvas_get_all(token, f"{base}/api/v1/calendar_events?{qs}")
        for ev in events:
            start = ev.get("start_at")
            if not start:
                continue
            date_str, time_str = _et_date_time(start, tz)
            items.append({
                "id": f"canvas-e{ev['id']}",
                "date": date_str,
                "time": time_str,
                "classId": cls["id"],
                "title": ev.get("title") or "Untitled event",
                "kind": "event",
                "points": None,
                "url": ev.get("html_url"),
                "source": "canvas",
                "done": False,
            })
    except (WorkerError, KeyError, ValueError, TypeError) as e:
        digest["failures"].append(f"canvas events {cls['id']}: {e}")
        log(f"FAILED canvas events {cls['id']}: {e}")

    return items


def sync_canvas_agenda(cfg: dict, classes: list[dict], digest: dict) -> None:
    """Build Canvas agenda items and bulk-upsert them to the NoteDawg server.
    Wholly non-fatal: every failure lands in digest["failures"] and the run
    carries on."""
    if not CANVAS_HOST:
        return
    try:
        canvas_cfg = load_canvas_config()
        tz = _eastern_tz()
    except (WorkerError, json.JSONDecodeError, OSError) as e:
        digest["failures"].append(f"canvas agenda skipped: {e}")
        log(f"canvas agenda skipped: {e}")
        return

    items: list[dict] = []
    for cls in classes:
        if not cls.get("canvasCourseId"):
            continue
        log(f"canvas agenda: fetching course {cls['canvasCourseId']} ({cls['id']})")
        items.extend(build_canvas_items(canvas_cfg, cls, tz, digest))
    if not items:
        log("canvas agenda: nothing to upsert")
        return

    # Bulk upsert REPLACES the stored item, so carry forward the done flags
    # GET the full agenda first, union with Canvas's
    # auto-done (submitted work). Done is sticky: a manual or automatic check
    # survives every later sync; unchecking mid-sync-window is the only loss.
    try:
        existing = api_json(cfg, "GET",
                            "/api/agenda?from=1970-01-01&to=9999-12-31") or []
        done_by_id = {it["id"]: bool(it.get("done"))
                      for it in existing if isinstance(it, dict) and it.get("id")}
        for item in items:
            item["done"] = done_by_id.get(item["id"], False) or bool(item.get("done"))
        upserted = 0
        for i in range(0, len(items), AGENDA_BATCH):
            batch = items[i:i + AGENDA_BATCH]
            resp = api_json(cfg, "POST", "/api/agenda/bulk",
                            body={"items": batch}) or {}
            upserted += int(resp.get("upserted") or 0)
        digest["agenda_upserted"] += upserted
        log(f"canvas agenda: upserted {upserted} item(s)")
    except WorkerError as e:
        digest["failures"].append(f"agenda upsert: {e}")
        log(f"FAILED agenda upsert: {e}")


# ---------------------------------------------------------------- cmd_run ----

def cmd_run(_args) -> int:
    cfg = load_config()
    digest = {
        "transcribed": [],
        "docs_uploaded": [],
        "agenda_upserted": 0,
        "failures": [],
        "style_notes_needed": [],
    }
    try:
        classes = api_json(cfg, "GET", "/api/classes") or []
    except WorkerError as e:
        digest["failures"].append(str(e))
        print(json.dumps(digest, indent=2))
        return 1
    classes_by_id = {c["id"]: c for c in classes}
    _cache_class_policy(classes)
    try:
        process_recordings(cfg, classes_by_id, digest)
    except WorkerError as e:
        digest["failures"].append(f"pending recordings: {e}")
    sync_docs(cfg, classes, digest)
    sync_canvas_agenda(cfg, classes, digest)
    print(json.dumps(digest, indent=2))
    did_work = digest["transcribed"] or digest["docs_uploaded"] or digest["agenda_upserted"]
    return 1 if digest["failures"] and not did_work else 0


# ------------------------------------------------------------- cmd_record ----

# ------------------------------------------------- recording policy gate ----
# The server gates recording twice (h_recording_upload and h_live_start): a
# class that is lockedOff, or whose recordingAllowed toggle is off, gets a 403.
# Before this, the laptop recorder learned that only AFTER filling a WAV, so
# `record --class se310` would happily capture a banned lecture and be refused
# at upload. The gate below runs before the microphone opens and mirrors the
# server rule exactly. It fails closed: a class it cannot vouch for is refused.


def _cache_class_policy(classes) -> None:
    """Remember the recording flags so an offline capture can still be checked
    against the last known truth. Best effort: a cache write never fails a run."""
    try:
        entries = {
            c["id"]: {
                "name": c.get("name") or c["id"],
                "recordingAllowed": bool(c.get("recordingAllowed")),
                "lockedOff": bool(c.get("lockedOff")),
            }
            for c in (classes or []) if c.get("id")
        }
        if not entries:
            return
        POLICY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = POLICY_CACHE_PATH.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fetchedAt": int(time.time() * 1000), "classes": entries},
                      f, indent=2)
        tmp.replace(POLICY_CACHE_PATH)
    except Exception:
        pass


def _read_policy_cache() -> dict:
    try:
        with open(POLICY_CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _assert_recording_allowed(cfg: dict, class_id: str, offline_ok: bool) -> None:
    """Refuse before the mic opens unless this class is cleared to be recorded.

    Live flags win. When the server cannot be reached the cached flags decide,
    and a cached no is final: --offline-ok cannot override a class Pat has
    already told the server not to record. Only a class with no cached verdict
    at all can be captured under an explicit --offline-ok, and it says so.
    """
    live_err = None
    try:
        classes = api_json(cfg, "GET", "/api/classes", timeout=30) or []
        _cache_class_policy(classes)
        cls = next((c for c in classes if c.get("id") == class_id), None)
        if cls is None:
            raise WorkerError(
                f"class {class_id!r} does not exist on the server; refusing to record."
            )
        name = cls.get("name") or class_id
        if cls.get("lockedOff"):
            raise WorkerError(
                f"recording is LOCKED OFF for {class_id!r} ({name}); "
                "refusing to open the microphone."
            )
        if not cls.get("recordingAllowed"):
            raise WorkerError(
                f"recordingAllowed is off for {class_id!r} ({name}); refusing to "
                "open the microphone. Flip the toggle in NoteDawg first if "
                "permission really was granted."
            )
        log(f"policy: recording allowed for {class_id} ({name}), checked live")
        return
    except WorkerError as e:
        if e.code is not None:
            raise           # the server answered; that answer stands
        live_err = e        # transport failure: fall through to the cache

    cached = _read_policy_cache()
    entry = (cached.get("classes") or {}).get(class_id)
    when = cached.get("fetchedAt")
    stamp = (time.strftime("%Y-%m-%d %H:%M", time.localtime(when / 1000))
             if isinstance(when, (int, float)) else "an unknown time")
    if entry is not None:
        name = entry.get("name") or class_id
        if entry.get("lockedOff") or not entry.get("recordingAllowed"):
            raise WorkerError(
                f"server unreachable ({live_err}), and the last known flags "
                f"(cached {stamp}) say recording is not allowed for "
                f"{class_id!r} ({name}). Refusing. --offline-ok does not "
                "override a cached no."
            )
        log(f"policy: server unreachable, using flags cached {stamp}: "
            f"recording allowed for {class_id} ({name})")
        return

    if not offline_ok:
        raise WorkerError(
            f"cannot verify the recording policy for {class_id!r}: server "
            f"unreachable ({live_err}) and no cached flags for that class. "
            "Refusing to open the microphone. If you know this class is cleared "
            "to record, rerun with --offline-ok to assert that yourself."
        )
    log(f"POLICY UNVERIFIED for {class_id}: server unreachable and nothing "
        "cached. Proceeding on --offline-ok, so YOU are asserting permission "
        "for this class. Never use this for a class that has not granted it.")


def _resolve_input_device(sd, wanted):
    """--device -> a sounddevice input index, and log which mic will be used.

    Accepts an index or a case-insensitive name substring. The name is logged
    even for the default, because the desk mic and a lecture-hall laptop mic
    are not interchangeable and the default is whichever Windows last picked.
    """
    def describe(idx: int) -> str:
        info = sd.query_devices(idx)
        return f"[{idx}] {info['name']} ({int(info['max_input_channels'])} in)"

    inputs = [(i, d) for i, d in enumerate(sd.query_devices())
              if int(d.get("max_input_channels") or 0) > 0]
    listing = "\n  ".join(describe(i) for i, _ in inputs) or "(none detected)"

    if wanted is None or not str(wanted).strip():
        try:
            default_idx = sd.default.device[0]
        except Exception:
            default_idx = None
        if default_idx is None or int(default_idx) < 0:
            log("input device: system default (sounddevice reports no index)")
            return None
        log(f"input device: {describe(int(default_idx))} (system default; "
            "pass --device to choose another)")
        return int(default_idx)

    text = str(wanted).strip()
    if text.lstrip("-").isdigit():
        idx = int(text)
        if not any(i == idx for i, _ in inputs):
            raise WorkerError(
                f"--device {idx} is not an input device. Available inputs:\n  {listing}"
            )
        log(f"input device: {describe(idx)} (--device)")
        return idx

    matches = [i for i, d in inputs if text.lower() in str(d.get("name", "")).lower()]
    if not matches:
        raise WorkerError(
            f"--device {text!r} matched no input device. Available inputs:\n  {listing}"
        )
    if len(matches) > 1:
        raise WorkerError(
            f"--device {text!r} is ambiguous, it matched:\n  "
            + "\n  ".join(describe(i) for i in matches)
        )
    log(f"input device: {describe(matches[0])} (--device {text!r})")
    return matches[0]


def cmd_record(args) -> int:
    cfg = load_config()
    try:
        import sounddevice as sd
        import soundfile as sf
    except ImportError:
        raise WorkerError(
            "sounddevice/soundfile are not installed for the 3.13 interpreter. "
            f"Run: {PYTHON} -m pip install sounddevice soundfile"
        ) from None

    class_id = args.class_id
    # Policy gate BEFORE the note, the live session, and the microphone.
    # Mirrors the server rule and fails closed (see _assert_recording_allowed).
    _assert_recording_allowed(cfg, class_id, getattr(args, "offline_ok", False))
    device = _resolve_input_device(sd, getattr(args, "device", None))
    note_id = args.note
    if not note_id:
        title = "Lecture " + time.strftime("%Y-%m-%d")
        log(f"creating note {title!r} in class {class_id}")
        note = api_json(cfg, "POST", f"/api/classes/{class_id}/notes", body={"title": title})
        note_id = note["id"]
        log(f"note created: {note_id}")

    started_at_ms = int(time.time() * 1000)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    wav_path = Path(cfg["work_dir"]) / f"rec-{class_id}-{stamp}.wav"
    wav_path.parent.mkdir(parents=True, exist_ok=True)

    # v1.4 live mode (default; --no-live disables). Any failure here just
    # means no live notes; the recording itself is never at risk.
    live_engine = None            # feeds blocks; None-ed if the feed breaks
    live_teardown_engine = None   # survives a feed failure for cleanup
    live_id = None
    if not getattr(args, "no_live", False):
        try:
            started = api_json(cfg, "POST", "/api/live/start",
                               body={"noteId": note_id, "classId": class_id},
                               timeout=30)
            live_id = started["liveId"]
            class_name = class_id
            try:
                classes = api_json(cfg, "GET", "/api/classes", timeout=30) or []
                class_name = next((c.get("name") for c in classes
                                   if c.get("id") == class_id), None) or class_id
            except Exception:
                pass
            live_engine = LiveNotesThread(cfg, live_id, class_name,
                                          wav_path.parent)
            live_teardown_engine = live_engine
            live_engine.start()
            log(f"live notes ON: session {live_id[:8]}, a pass every "
                f"~{int(LIVE_INTERVAL_SEC)}s (--no-live to disable)")
        except Exception as e:
            live_engine = None
            log(f"live notes unavailable ({e}); recording continues without them")

    log(f"recording to {wav_path}")
    log("16 kHz mono WAV, flushed every 60s (crash-safe). Ctrl+C to stop.")
    frames = 0
    try:
        stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                                dtype="int16", device=device)
        stream.start()
        start = time.monotonic()
        last_status = start
        last_flush = start
        try:
            with sf.SoundFile(str(wav_path), mode="w", samplerate=SAMPLE_RATE,
                              channels=1, subtype="PCM_16") as wav:
                while True:
                    data, _overflowed = stream.read(SAMPLE_RATE // 2)  # 0.5s blocks
                    wav.write(data)
                    frames += len(data)
                    if live_engine is not None:
                        try:
                            live_engine.add(data)
                        except Exception as e:
                            log(f"live notes feed failed, disabling live: {e}")
                            live_engine.begin_stop()
                            live_engine = None
                    now = time.monotonic()
                    if now - last_flush >= 60:
                        wav.flush()
                        last_flush = now
                    if now - last_status >= 30:
                        log(f"  elapsed {fmt_ts(now - start)}")
                        last_status = now
                    if args.stop_after and (now - start) >= args.stop_after:
                        log(f"--stop-after {args.stop_after}s reached")
                        break
        except KeyboardInterrupt:
            log("stopped by Ctrl+C")
        finally:
            stream.stop()
            stream.close()

        duration_sec = int(round(frames / SAMPLE_RATE))
        log(f"recorded {fmt_ts(duration_sec)} ({wav_path.stat().st_size} bytes)")
        if live_teardown_engine is not None:
            # final live tick transcribes in the background while we upload
            live_teardown_engine.begin_stop()
        if duration_sec == 0:
            raise WorkerError("no audio captured; nothing to upload")

        query = urllib.parse.urlencode({
            "classId": class_id,
            "mime": "audio/wav",
            "durationSec": duration_sec,
            "source": "laptop",
            "startedAt": started_at_ms,
        })
        try:
            meta = api_upload_file(
                cfg, f"/api/notes/{note_id}/recordings?{query}",
                wav_path, "audio/wav",
            )
        except WorkerError as e:
            if e.code == 403:
                raise WorkerError(
                    f"Server refused the upload (403): recording is not allowed "
                    f"for class {class_id!r} (recordingAllowed off or lockedOff). "
                    f"The audio is kept at {wav_path}."
                ) from None
            raise WorkerError(f"upload failed: {e}. The audio is kept at {wav_path}.") from None
        log(f"uploaded: recording {meta['id']} status={meta['status']}")
        log(f"local copy kept at {wav_path} (safe to delete once notes appear)")
        return 0
    finally:
        # contract order: full upload above, then live stop, then unload.
        # Runs on EVERY exit (mic failure included) so no live session leaks.
        _live_teardown(cfg, live_teardown_engine, live_id)


# --------------------------------------------------------- cmd_live_watch ----

def _ensure_streams() -> None:
    """Under pythonw (the logon task) there is no console: sys.stdout and
    sys.stderr are None and any library print would crash. Point both at a
    log file so live-watch can run headless."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path = Path.home() / ".notedawg" / "live-watch.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
            log_path.replace(log_path.with_suffix(".log.old"))
    except OSError:
        pass
    f = open(log_path, "a", buffering=1, encoding="utf-8", errors="replace")
    if sys.stdout is None:
        sys.stdout = f
    if sys.stderr is None:
        sys.stderr = f
    log(f"--- live-watch started {time.strftime('%Y-%m-%d %H:%M:%S')} ---")


def _class_name_for(cfg: dict, class_id, cache: dict) -> str:
    """classId -> display name for the extraction prompt (id on any failure)."""
    if class_id in cache:
        return cache[class_id]
    try:
        for c in api_json(cfg, "GET", "/api/classes", timeout=30) or []:
            if c.get("id") and c.get("name"):
                cache[c["id"]] = c["name"]
    except Exception as e:
        log(f"live-watch: classes fetch failed: {e}")
    return cache.get(class_id) or str(class_id or "unknown class")


def _consume_live_session(cfg: dict, meta: dict, model_bundle, work_dir: Path,
                          sent: dict, class_names: dict) -> None:
    """Drain one iPad live session: pull every chunk after consumedSeq,
    GPU-transcribe it, extract LiveNotes, POST notes + tail + consumedSeq.
    A failing chunk logs and leaves the rest for the next round."""
    live_id = meta["liveId"]
    consumed = int(meta.get("consumedSeq") or 0)
    chunks = api_json(cfg, "GET", f"/api/live/{live_id}/chunks?after={consumed}",
                      timeout=30) or []
    session_sent = sent.setdefault(live_id, set())
    class_name = _class_name_for(cfg, meta.get("classId"), class_names)
    for ch in sorted(chunks, key=lambda c: int(c.get("seq") or 0)):
        seq = int(ch.get("seq") or 0)
        if seq <= consumed:
            continue
        ext = ext_for_mime(ch.get("mime") or "")
        chunk_path = work_dir / f"{live_id[:8]}-{seq}.{ext}"
        try:
            api_download(cfg, f"/api/live/{live_id}/chunk/{seq}", chunk_path,
                         timeout=120)
            _header, lines, _dur = transcribe_file(model_bundle, chunk_path)
            # Chunk seq N starts ~(N-1)*45s into the session: seqs are 1-based
            # and the iPad cycles MediaRecorder about every 45s. APPROXIMATE by
            # design; the exact timestamps come from the full recording after
            # class.
            shifted = shift_lines(lines, (seq - 1) * LIVE_INTERVAL_SEC)
            fresh = _dedupe_fresh(extract_live_notes(shifted, class_name),
                                  session_sent)
            api_json(cfg, "POST", f"/api/live/{live_id}/notes",
                     body={"notes": fresh,
                           "transcriptTail": shifted[-LIVE_TAIL_LINES:],
                           "consumedSeq": seq}, timeout=30)
            # PUP runs on the same chunk, from the same transcript, but is a
            # different job: live notes RECORD what was said, PUP RESPONDS to
            # it. Failures here never touch the notes path above, which is the
            # one Pat actually depends on during a lecture. The server is the
            # authority on whether PUP may run for this class at all; a 403 is
            # a normal answer and pup_post treats it as one.
            pups = []
            note_id_for_pup = meta.get("noteId")
            if note_id_for_pup:
                try:
                    # THE MAIN JOB: keep the shared notes document filling in
                    # as the lecture happens. Runs every chunk, from the first,
                    # with no gate and nothing to accept. Pat asked for notes
                    # that appear, not proposals that wait.
                    wrote = pup_take_notes(cfg, note_id_for_pup, shifted, class_name)
                except Exception as e:
                    wrote = 0
                    log(f"pup note taking skipped for chunk {seq}: {e}")

                try:
                    budget = pup_budget_left(live_id)
                    if budget <= 0:
                        pups = []
                        if seq % 20 == 0:
                            log(f"pup: session budget spent for {live_id[:8]}")
                    else:
                        pups = pup_propose(shifted, class_name)[:budget]
                        pup_spend(live_id, len(pups))
                        pup_post(cfg, note_id_for_pup, pups)
                except Exception as e:
                    log(f"pup skipped for chunk {seq}: {e}")

            log(f"live-watch: {live_id[:8]} chunk {seq}: {len(lines)} line(s), "
                f"+{len(fresh)} note(s), {locals().get('wrote', 0)} pup-block(s), "
                f"{len(pups)} pup-tip(s)")
        except Exception as e:
            log(f"live-watch: {live_id[:8]} chunk {seq} failed "
                f"(retry next round): {e}")
            break
        finally:
            try:
                chunk_path.unlink()
            except OSError:
                pass


# ------------------------------------------------ v1.6: desktop file edits ----
#
# Pat clicks "Edit on desktop" in NoteDawg; the server parks an edit request;
# this worker (already running for live notes) downloads the file, opens it in
# ONLYOFFICE Desktop Editors, and uploads a new version every time he saves.
# When ONLYOFFICE is not installed the OS default handler (Word/Excel/
# PowerPoint) opens it instead: the save-back watch is mtime based, so the
# feature works either way.

OFFICE2PDF = Path(__file__).resolve().parent / "office2pdf.ps1"
PREVIEW_EXTS = (".doc", ".docx", ".odt", ".rtf", ".txt", ".xls", ".xlsx",
                ".ods", ".csv", ".ppt", ".pptx", ".odp")
ONLYOFFICE_CANDIDATES = (
    r"C:\Program Files\ONLYOFFICE\DesktopEditors\DesktopEditors.exe",
    r"C:\Program Files (x86)\ONLYOFFICE\DesktopEditors\DesktopEditors.exe",
    os.path.expandvars(
        r"%LOCALAPPDATA%\Programs\ONLYOFFICE\DesktopEditors\DesktopEditors.exe"),
)
EDIT_SESSION_MAX_SEC = 8 * 3600
_edit_threads: dict = {}


def find_desktop_editor():
    """ONLYOFFICE Desktop Editors path, or None to use the default handler."""
    for candidate in ONLYOFFICE_CANDIDATES:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def set_edit_status(cfg: dict, file_id: str, status: str, message=None) -> None:
    try:
        api_json(cfg, "POST", f"/api/files/{file_id}/edit-status",
                 body={"status": status, "message": message})
    except WorkerError as e:
        log(f"files: could not set status {status} on {file_id[:8]}: {e}")


def make_preview(cfg: dict, file_id: str, local: Path) -> bool:
    """Render a PDF preview with Office COM and upload it. Never fatal."""
    if local.suffix.lower() not in PREVIEW_EXTS:
        return False
    # Office COM SaveAs refuses paths over 255 characters and the work dir can
    # be deep, so the whole conversion happens in a short scratch directory.
    base = Path(os.environ.get("TEMP") or Path.home() / ".notedawg") / "nd-prev"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path.home() / ".notedawg" / "nd-prev"
        base.mkdir(parents=True, exist_ok=True)
    # a fresh dir per attempt: a leftover still locked by Office can never
    # block the next preview
    short = Path(tempfile.mkdtemp(dir=str(base)))
    stem = file_id[:8]
    work_src = short / (stem + local.suffix.lower())
    pdf = short / (stem + ".pdf")
    try:
        shutil.copyfile(local, work_src)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(OFFICE2PDF), "-InputFile", str(work_src),
             "-OutputFile", str(pdf)],
            capture_output=True, text=True, timeout=300)
        if proc.returncode != 0 or not pdf.exists():
            log(f"files: preview failed for {local.name}: "
                f"{(proc.stderr or '').strip()[:160]}")
            return False
        api_upload_file(cfg, f"/api/files/{file_id}/preview", pdf,
                        "application/pdf")
        log(f"files: preview uploaded for {local.name}")
        return True
    except (subprocess.SubprocessError, OSError, WorkerError) as e:
        log(f"files: preview error for {local.name}: {e}")
        return False
    finally:
        shutil.rmtree(short, ignore_errors=True)


def _watch_edit_session(cfg: dict, meta: dict, local: Path, proc) -> None:
    """Upload a new version on every save until the editor closes."""
    file_id = meta["id"]
    try:
        last = local.stat().st_mtime
    except OSError:
        last = 0.0
    saves = 0
    deadline = time.time() + EDIT_SESSION_MAX_SEC
    try:
        while time.time() < deadline:
            time.sleep(3)
            editor_gone = proc is not None and proc.poll() is not None
            try:
                mtime = local.stat().st_mtime
            except OSError:
                if editor_gone:
                    break
                continue
            if mtime != last:
                time.sleep(2)  # let the write settle before reading
                try:
                    if local.stat().st_mtime != mtime:
                        continue
                except OSError:
                    continue
                last = mtime
                try:
                    updated = api_upload_file(
                        cfg, f"/api/files/{file_id}/version", local,
                        "application/octet-stream")
                    saves += 1
                    version = (updated or {}).get("version", "?") \
                        if isinstance(updated, dict) else "?"
                    log(f"files: {local.name} saved as v{version}")
                    set_edit_status(cfg, file_id, "saved",
                                    f"saved as v{version}")
                    make_preview(cfg, file_id, local)
                except WorkerError as e:
                    log(f"files: upload failed for {local.name}: {e}")
                    set_edit_status(cfg, file_id, "failed", str(e)[:200])
            if editor_gone:
                break
    finally:
        set_edit_status(cfg, file_id, "idle",
                        f"{saves} save(s) this session" if saves else None)
        _edit_threads.pop(file_id, None)


def start_edit_session(cfg: dict, meta: dict) -> None:
    """Download the file, open it in an editor, and watch it in a thread."""
    file_id = meta["id"]
    if file_id in _edit_threads:
        return
    name = os.path.basename(meta.get("name") or "document")
    work = Path(cfg["work_dir"]) / "edit" / file_id
    work.mkdir(parents=True, exist_ok=True)
    local = work / name
    try:
        api_download(cfg, f"/api/files/{file_id}", local)
    except WorkerError as e:
        log(f"files: download failed for {name}: {e}")
        set_edit_status(cfg, file_id, "failed", f"download failed: {e}"[:200])
        return
    editor = find_desktop_editor()
    try:
        if editor:
            proc = subprocess.Popen([editor, str(local)])
            opened_with = "ONLYOFFICE"
        else:
            os.startfile(str(local))  # noqa: S606 - default handler by design
            proc = None
            opened_with = "the default app"
    except OSError as e:
        log(f"files: could not open {name}: {e}")
        set_edit_status(cfg, file_id, "failed", f"could not open: {e}"[:200])
        return
    log(f"files: opened {name} in {opened_with}")
    set_edit_status(cfg, file_id, "opened", f"open in {opened_with}")
    t = threading.Thread(target=_watch_edit_session,
                         args=(cfg, meta, local, proc), daemon=True)
    _edit_threads[file_id] = t
    t.start()


def poll_file_edits(cfg: dict) -> None:
    """One round: start a session for every parked edit request."""
    try:
        pending = api_json(cfg, "GET", "/api/files/edit-requests") or []
    except WorkerError as e:
        log(f"files: edit-request poll failed: {e}")
        return
    for meta in pending:
        if isinstance(meta, dict) and meta.get("id"):
            start_edit_session(cfg, meta)


def backfill_previews(cfg: dict, limit: int = 3) -> None:
    """Render previews for files that have none, a few per round."""
    try:
        classes = api_json(cfg, "GET", "/api/classes") or []
    except WorkerError:
        return
    done = 0
    for cls in classes:
        if done >= limit:
            return
        try:
            files = api_json(cfg, "GET", f"/api/classes/{cls['id']}/files") or []
        except WorkerError:
            continue
        for meta in files:
            if done >= limit:
                return
            if meta.get("hasPreview") or not isinstance(meta.get("id"), str):
                continue
            name = os.path.basename(meta.get("name") or "document")
            if not name.lower().endswith(PREVIEW_EXTS):
                continue
            work = Path(cfg["work_dir"]) / "preview" / meta["id"]
            work.mkdir(parents=True, exist_ok=True)
            local = work / name
            try:
                api_download(cfg, f"/api/files/{meta['id']}", local)
            except WorkerError:
                continue
            if make_preview(cfg, meta["id"], local):
                done += 1


def cmd_files_watch(args) -> int:
    """Standalone edit-request loop (live-watch also runs this each round)."""
    cfg = load_config()
    log(f"files-watch: polling {cfg['server_url']} every {args.poll}s")
    editor = find_desktop_editor()
    log(f"files-watch: editor = {editor or 'default OS handler (ONLYOFFICE not installed)'}")
    rounds = 0
    try:
        while True:
            poll_file_edits(cfg)
            rounds += 1
            if rounds % 6 == 0:
                backfill_previews(cfg)
            time.sleep(max(3.0, float(args.poll)))
    except KeyboardInterrupt:
        log("files-watch: stopped")
    return 0


def cmd_live_watch(args) -> int:
    """Persistent GPU sidecar for iPad-originated live sessions: poll
    /api/live/active, transcribe unconsumed chunks, extract LiveNotes, POST
    notes + consumedSeq. Loops forever; every error is logged and the loop
    continues; Ctrl+C (or task End) exits cleanly."""
    _ensure_streams()
    cfg = load_config()
    poll = max(float(args.poll), 3.0)
    work_dir = Path(cfg["work_dir"]) / "live-watch"
    work_dir.mkdir(parents=True, exist_ok=True)
    model_bundle = None       # loaded lazily ONCE, then kept warm
    class_names: dict = {}
    sent: dict = {}           # liveId -> normalized note texts already posted
    llm_hot = False           # an extraction ran since the last unload
    log(f"live-watch: polling {cfg['server_url']} every {int(poll)}s")
    while True:
        try:
            sessions = api_json(cfg, "GET", "/api/live/active", timeout=30) or []
            active_ids = {m.get("liveId") for m in sessions if m.get("liveId")}
            # laptop `record` sessions post their own notes and keep
            # lastSeq == consumedSeq == 0, so they fall out here naturally
            todo = [m for m in sessions if m.get("liveId")
                    and int(m.get("lastSeq") or 0) > int(m.get("consumedSeq") or 0)]
            if todo and model_bundle is None:
                model_bundle = load_model()
            for meta in todo:
                _consume_live_session(cfg, meta, model_bundle, work_dir,
                                      sent, class_names)
                llm_hot = True
            for gone in list(sent):
                if gone not in active_ids:
                    sent.pop(gone, None)
            if llm_hot and not sessions:
                unload_llm()  # session(s) over: give the VRAM back
                llm_hot = False
        except KeyboardInterrupt:
            log("live-watch: stopped")
            return 0
        except Exception as e:
            log(f"live-watch: round failed, continuing: {e}")
        try:
            poll_file_edits(cfg)  # v1.6: one always-on process does both
        except Exception as e:  # file work must never kill live notes
            log(f"files: poll error: {e}")
        try:
            time.sleep(poll)
        except KeyboardInterrupt:
            log("live-watch: stopped")
            return 0


# --------------------------------------------------------- cmd_test_audio ----

def cmd_test_audio(args) -> int:
    audio_path = Path(args.file)
    if not audio_path.is_file():
        raise WorkerError(f"file not found: {audio_path}")
    model_bundle = load_model()
    header, lines, duration = transcribe_file(model_bundle, audio_path)
    out_path = Path(str(audio_path) + ".transcript.txt")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(lines) + "\n")
    log(f"wrote {out_path}")
    print(header + "\n".join(lines[:20]))
    if len(lines) > 20:
        print(f"... ({len(lines) - 20} more lines in {out_path})")
    minutes = max(duration / 60.0, 1.0 / 60.0)
    print(f"\n{len(lines)} segments over {fmt_ts(duration)} "
          f"({len(lines) / minutes:.1f}/min)")
    return 0


# -------------------------------------------------------- cmd_suggest_events ----

# Calendar entries that mark a deadline or a cancelled meeting are never a
# session anyone records, so they make useless new-note titles. This filter used
# to live in the agent's judgment and had to be re-derived every run, which is
# how it got dropped on 2026-09-15. Deterministic here instead.
def _is_non_session_title(title: str) -> bool:
    t = " " + title.lower().strip() + " "
    return (" due " in t or " no class " in t
            or " cancelled " in t or " canceled " in t)


def cmd_suggest_events(args) -> int:
    """Push new-note title suggestions to the server (API-CONTRACT v1.5).

    The calendar fetch itself needs Composio and so stays with the agent, but
    the POST is deterministic work: keeping it here means the agent never
    handles the bearer token and the call rides the same already-permitted
    worker invocation as everything else.
    """
    cfg = load_config()
    raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
    events = raw.get("events") if isinstance(raw, dict) else raw
    if not isinstance(events, list):
        raise WorkerError("expected a JSON array of events, or {\"events\": [...]}")

    clean = []
    skipped = []
    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            raise WorkerError(f"event {i} is not an object")
        title = str(ev.get("title") or "").strip()
        start = ev.get("start")
        if not title:
            raise WorkerError(f"event {i} has an empty title")
        if not isinstance(start, int) or isinstance(start, bool):
            raise WorkerError(f"event {i} ({title!r}) needs an integer ms-epoch start")
        end = ev.get("end")
        if end is not None and (not isinstance(end, int) or isinstance(end, bool)):
            raise WorkerError(f"event {i} ({title!r}) end must be a ms epoch or null")
        if _is_non_session_title(title):
            skipped.append(title)
            continue
        clean.append({"title": title, "start": start, "end": end})

    if skipped:
        log("suggest: skipped %d non-session marker(s): %s"
            % (len(skipped), ", ".join(skipped)))
    dropped = max(0, len(clean) - 50)
    clean = clean[:50]
    # The endpoint replaces the whole set, so an empty list is a real "clear".
    res = api_json(cfg, "POST", "/api/suggest/events", {"events": clean})
    count = (res or {}).get("count", len(clean))
    log(f"suggest: pushed {count} event(s)" + (f", dropped {dropped} over the cap" if dropped else ""))
    print(json.dumps({"suggest_events": count, "dropped": dropped,
                      "skipped": skipped}, indent=2))
    return 0


# ------------------------------------------------------------------- main ----

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:]) if argv is None else argv
    if not argv:
        argv = ["run"]
    ap = argparse.ArgumentParser(
        prog="notedawg_worker",
        description="NoteDawg laptop worker",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("run", help="process pending recordings + sync slide decks")

    rec = sub.add_parser("record", help="record a lecture on the laptop mic")
    rec.add_argument("--class", dest="class_id", required=True,
                     help="class id, e.g. ds210")
    rec.add_argument("--note", default=None,
                     help="note id to attach to (default: create 'Lecture YYYY-MM-DD')")
    rec.add_argument("--stop-after", type=float, default=None,
                     help="stop automatically after N seconds")
    rec.add_argument("--no-live", dest="no_live", action="store_true",
                     help="disable the live notes engine (v1.4; on by default)")
    rec.add_argument("--device", default=None,
                     help="input device index or name substring "
                          "(default: the Windows default input, logged at start)")
    rec.add_argument("--offline-ok", dest="offline_ok", action="store_true",
                     help="assert recording permission yourself when the server "
                          "is unreachable AND the class has no cached flags; "
                          "cannot override a cached no")

    lw = sub.add_parser("live-watch",
                        help="poll for iPad live sessions and post LiveNotes")
    lw.add_argument("--poll", type=float, default=15,
                    help="seconds between /api/live/active polls (default 15)")

    fw = sub.add_parser("files-watch",
                        help="poll for desktop edit requests on class files")
    fw.add_argument("--poll", type=float, default=10,
                    help="seconds between edit-request polls (default 10)")

    test = sub.add_parser("test-audio", help="transcribe one local file, no server")
    test.add_argument("file", help="audio file to transcribe")

    sug = sub.add_parser("suggest-events",
                         help="push new-note title suggestions from a JSON file")
    sug.add_argument("file",
                     help='JSON file: [{title, start, end}] or {"events": [...]}')

    args = ap.parse_args(argv)
    try:
        if args.cmd == "run":
            return cmd_run(args)
        if args.cmd == "record":
            return cmd_record(args)
        if args.cmd == "live-watch":
            return cmd_live_watch(args)
        if args.cmd == "files-watch":
            return cmd_files_watch(args)
        if args.cmd == "test-audio":
            return cmd_test_audio(args)
        if args.cmd == "suggest-events":
            return cmd_suggest_events(args)
        ap.error(f"unknown command {args.cmd}")
    except WorkerError as e:
        log(f"ERROR: {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
