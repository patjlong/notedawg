# NoteDawg

A self-hosted lecture notebook for marking up slides, recording permitted lectures, and replaying the audio alongside your notes.

![TypeScript](https://img.shields.io/badge/TypeScript-PWA-3178C6) ![Python](https://img.shields.io/badge/Python-stdlib%20server-3776AB) ![License](https://img.shields.io/badge/license-MIT-238636)

![NoteDawg editor showing ink over a fictional Data Systems lecture slide](docs/slide-annotation.png)

[View the sample library](docs/sample-library.png) · [Read the API contract](docs/API-CONTRACT.md) · [Read my reflection](REFLECTION.md)

## What it does

- Organizes a semester into classes, lecture notes, slide decks, and an agenda.
- Renders PDF slides and layers pressure-sensitive ink, highlights, and typed notes over them.
- Caches note pages on the device and syncs pending edits when the server is reachable.
- Queues permitted lecture recordings for local transcription and connects timestamped notes to audio playback.

## Why I built it

I wanted to write on lecture slides on my iPad, then find the relevant part of the audio when I studied on my laptop. I built NoteDawg to keep those pieces together and make recording permissions a setting I could enforce for each class.

I directed the design and controls. AI coding assistants, including Claude Code and Codex, helped implement and review the code.

## Architecture

```mermaid
flowchart LR
    I["iPad Safari / installed PWA"] --> W["React + TypeScript"]
    D["Windows app window"] --> W
    W <--> C[("IndexedDB")]
    W <-->|HTTPS over private network| S["Python HTTP server"]
    S <--> F[("JSON + PDF + audio files")]
    S <-->|Authorized work queue and transcript| G["Windows transcription worker"]
    G --> M["faster-whisper"]
    G --> V["Timestamped Markdown"]
```

| Component | Role |
| --- | --- |
| `web/` | Vite PWA with pdf.js for slide rendering, perfect-freehand for ink, and IndexedDB for local pages and pending edits. |
| `server/` | Single-file Python API and static host. Stores note state and media on disk and serves byte ranges for playback. |
| `desktop/` | Python WebView2 shell and a separate Chrome/Edge app-window launcher. Both take a configurable URL. |
| `worker/` | Python CLI for transcription, Markdown transcripts, and optional slide, agenda, and live-note workflows. |

## How it works

- **Ink and sync.** PDF rendering and ink use separate layers. Only nearby pages need full canvases. The server assigns page revisions and keeps the previous page on disk. Simultaneous edits to the same page use last-write-wins.
- **Recording policy.** Recording and experimental AI notes start off. Class-level locks block enablement. The laptop recorder also checks policy before it opens the microphone.
- **Trust boundary.** The server binds to loopback by default. A private HTTPS proxy can serve remote devices. Browsers use a secure session cookie and passwords are salted and hashed with PBKDF2. The worker uses a separately provisioned bearer token. Finish first-run account setup locally before making the server reachable on a private network.
- **Transcription.** The worker pulls pending audio, runs faster-whisper with CUDA-first model selection and a CPU fallback, and posts timestamped text against the recording ID. It also writes a local Markdown copy. Recognized text can contain errors and remains reviewable against the audio.

## Quickstart

Use Node.js 22, npm, Python 3.12, PowerShell, and a Chromium browser. The schedule tests also need the IANA time zone database. On Windows, install the tzdata package in the test interpreter if it is absent. From the repository root, build the client.

```powershell
Push-Location web
npm.cmd ci
npm.cmd run build
Pop-Location
```

Start the Python server in the same terminal with an isolated local demo directory.

```powershell
$env:NOTEDAWG_HOST = '127.0.0.1'
$env:NOTEDAWG_PORT = '8090'
$env:NOTEDAWG_STATIC = (Resolve-Path web/dist).Path
$env:NOTEDAWG_DATA = Join-Path $PWD 'runtime/demo/data'
$env:NOTEDAWG_AUTH_DIR = Join-Path $PWD 'runtime/demo/auth'
$env:NOTEDAWG_TOKEN_FILE = Join-Path $env:NOTEDAWG_AUTH_DIR 'token'
python server/server.py
```

Open `http://127.0.0.1:8090/` in Chromium, create a local login, and choose **Data Systems** to make a note. The server initializes the fictional schedule on an empty data directory. The browser demo needs no model, microphone, Canvas account, or private network. The example environment values and optional setup details are in [configuration](docs/configuration.md).

## Tests

```powershell
python server/test_server.py
```

**168 checks passed, 0 failed** on Python 3.12. The test script launches an isolated loopback server and exercises login, class policy, note saves, PDF import, audio range requests, transcript updates, and live-session routes. The production web build passed with TypeScript and Vite. The screenshots came from that build using a real local server, sample notes, and a fictional PDF.

## Project status and limitations

This is a personal-use prototype for a trusted private network. This snapshot verified browser login, sample data, PDF rendering, and ink display locally. iPad hardware, Windows launchers, GPU inference, and macOS deployment were outside that verification. Transcription needs the worker and a local model. Canvas, Ollama, and ONLYOFFICE are optional integrations with separate setup. Backups, account recovery, and access management are operator responsibilities. `npm audit fix` without `--force` updated source-map-js past GHSA-68fv-2mgg-jv7q. Two toolchain findings remain because clearing them would install Vite 8: esbuild is moderate (GHSA-67mh-4wv8-2f99, development server) and Vite is high (development-server issues through Vite 6.4.3, including GHSA-587h-7wmj-h5pm). Vite also warned that the client bundle is larger than 500 kB.

## Repo layout

```text
notedawg/
├── desktop/           Windows launchers and app icon
├── docs/              Screenshots, configuration, and component contracts
├── server/            Python API, fictional seed, API tests, and Mac helper
├── web/
│   ├── public/        PWA manifest, service worker, and assets
│   ├── scripts/       Icon generation
│   └── src/           React views, ink, PDF, audio, and sync
├── worker/            Transcription CLI, prompts, and optional Windows helpers
├── .env.example
├── LICENSE
├── LICENSING.md
├── README.md
└── REFLECTION.md
```
