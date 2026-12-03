# Reflection

## Why I built it

I wanted Notability-style lecture notes without a subscription or cloud account: ink over slides on my iPad, recording when permitted, and local transcription on my Windows laptop and Mac mini over my private network. Notes stay JSON, PDF, and Markdown on my own disks, with study notes exported to Obsidian and audio linked to slides. I also replaced the Word scratchpad I kept beside NoteDawg with an in-app study partner (PUP). On 31 August 2026 I froze new features for a two-week classroom crash test, keeping Notability as fallback.

## What went wrong and what I did

In my first crash-test lecture, live notes failed silently. Ollama was down, so regex took every chunk and returned 0 notes plus one fragment across 17 chunks. An empty feed looked like a quiet lecture until a post-class log check spotted it. Now `ensure_ollama()` starts Ollama on demand and announces degraded mode once per session, confirmed in a 4 October 2026 log.

When local models ran, output was noisy. One class produced 75 PUP proposals in 75 minutes, 65 of them ordinary definitions, and one session ran 80 minutes with no Stop button. Exact-substring grounding muted PUP because small models paraphrase, while a `qwen3:8b` run kept just 1 of 20 lines. We added a quality gate, session budget, Stop button, and word-overlap grounding tied to transcript quotes so I can verify claims against audio.

Separate checks caught bugs that slipped past tests. Version 1.11 passed 141 of 141 checks yet shipped a PDF text layer missing `--scale-factor` (breaking selection) and unhandled `AbortException` errors on zoom; a parallel investigation caught it after deploy. Later, an adversarial review caught a save race in the document bridge (an empty user list means draining, not closed) plus an SSRF flaw and silent save failures from unverified callback hosts. The server now rewrites that host and tracks explicit liveness states.

Recording consent also started too late. Banned classes were originally blocked only at upload (403), after audio existed. I moved the gate ahead of opening the microphone, made it fail closed with a cached "no" treated as final, and verified no server code path can clear PUP's hard lock (`pupLockedOff`).

## How I keep AI-written code honest

Claude Fable 5 (via Claude Code) co-wrote v1.0 to v1.8, Claude built v1.9 to v1.12, Claude Opus 5 wrote v1.14, and Cursor co-authored a dependency fix. Codex prepared this export, Grok reviewed it, and Claude Code leak-screened it. At runtime, `llama3.2` on Ollama drives live notes and PUP, while `faster-whisper` (`distil-large-v3`, `medium.en`, `small.en`) transcribes. This snapshot passed 168 Python 3.12 server checks and a Vite build, while iPad hardware, GPU inference, and macOS deployment stayed outside verification.

I am a business information systems student, not a computer science major or deeply technical engineer. My role is reading TypeScript and Python code, checking data models, and sketching permission flows in UML, while AI wrote most of the code without me reviewing every line.

## What I'd do differently

In Edge, the embedded document editor still stalls silently in its iframe after four wrong guesses, so Chrome is default with Edge as fallback; I would add server diagnostics before guessing across boundaries.

## Skills applied

- I used TypeScript, React, Pointer Events, pdf.js, and perfect-freehand to keep annotation and document rendering in separate layers.
- I used IndexedDB and a sync queue to keep local edits accessible when the server was temporarily unreachable.
- I built a Python stdlib HTTP API with file-backed persistence, session cookies, streaming uploads, and byte-range playback.
- I used faster-whisper to turn audio into timestamped text and connected the result to the original recording and note.
- I designed course-level permissions for recording and AI-assisted notes and exercised those boundaries with HTTP integration tests.
