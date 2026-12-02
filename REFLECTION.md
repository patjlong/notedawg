# Reflection

## Skills applied

- I used TypeScript, React, Pointer Events, pdf.js, and perfect-freehand to keep annotation and document rendering in separate layers.
- I used IndexedDB and a sync queue to keep local edits accessible when the server was temporarily unreachable.
- I built a Python stdlib HTTP API with file-backed persistence, session cookies, streaming uploads, and byte-range playback.
- I used faster-whisper to turn audio into timestamped text and connected the result to the original recording and note.
- I designed course-level permissions for recording and AI-assisted notes and exercised those boundaries with HTTP integration tests.

## What I learned

- I originally checked recording permission at upload time. That was too late because the laptop could already have captured the lecture. I moved the check ahead of opening the microphone and kept the server-side check as well.
- A long deck can put pressure on an iPad browser. Keeping canvases for nearby pages gave me a way to limit work while preserving the scroll layout.
- A transcription is easier to check when it points back to the audio. Timestamps helped me keep that connection through the worker, server, and replay UI.
- Offline edits and shared edits need explicit rules. I had to decide what the app should do when a device reconnects and the server already has another page revision.

## Real-world use and career relevance

I see the same problems in internal AI tools that work with meeting audio or business documents. The team needs to know where data lives, who can process it, and how to check a generated result against its source. NoteDawg gave me practice enforcing permissions at multiple points, keeping a worker separate from the application server, and verifying the workflow with an isolated test environment. Those are the parts I want to carry into applied AI and security work.
