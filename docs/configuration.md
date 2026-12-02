# Configuration

The [README](../README.md) starts the built web app and Python server together. The settings in [.env.example](../.env.example) are a reference. Set variables in the process environment before launching the component.

## Local data

The Python server stores user data in `NOTEDAWG_DATA` and account and session data in `NOTEDAWG_AUTH_DIR`. Set both to new directories for a demo. Use the bundled fictional courses for screenshots or walkthroughs.

## Private network and iPad

Run the Python server on loopback and point a private HTTPS proxy at it. Complete the browser account setup before granting access through the proxy. Open the resulting HTTPS URL in Safari and choose **Add to Home Screen** from the Share menu. HTTPS supports secure cookies, microphone access, and the service worker on a remote device.

For a manual macOS install, `server/deploy.sh` uploads the built PWA and server over SSH and configures a user-level launchd job. Run it from the repository root after installing the web dependencies. Set `NOTEDAWG_SSH_HOST` to the destination, such as `notes-user@notes.example.com`. Set `NOTEDAWG_TAILSCALE_SERVE=1` if the Mac has the Tailscale GUI app and should serve privately on port 8443. `NOTEDAWG_HEALTH_URL` optionally checks the exact client-facing health URL. The launchd helper expects an SSH login that owns the app and has an active GUI session. Review its directory swap and service restart before use.

## Windows and transcription

Set `NOTEDAWG_URL` for either Windows launcher. Run `desktop/NoteDawg.vbs` for the Chrome/Edge app window. The Python shell requires pywebview and the WebView2 runtime.

The worker CLI is available with `python worker/notedawg_worker.py --help`. Its `run` command creates a configuration template at `~/.notedawg/worker.json` on first run. Set `server_url`, `vault_term_dir` (the root of the per-class course folders), and `work_dir`. Provision a matching server token file for `NOTEDAWG_TOKEN_FILE` and pass its value to the worker as `NOTEDAWG_WORKER_TOKEN` through your local credential manager.

Use a Python environment with faster-whisper and pypdf installed. The optional microphone commands also need sounddevice and soundfile. CUDA inference requires compatible NVIDIA libraries. Model weights are obtained separately when the worker first loads a model. `test-audio FILE` runs the local model against one file. The optional live-note watcher uses Ollama on localhost for extraction, with a regex fallback for basic live notes.

Canvas sync is opt-in through `NOTEDAWG_CANVAS_HOST`. Use your Canvas HTTPS origin and a local configuration containing `base_url` and its credential, with a path supplied by `NOTEDAWG_CANVAS_CONFIG`. Replace the fictional course IDs for real Canvas sync. For ONLYOFFICE, set `NOTEDAWG_OFFICE_DS_PUBLIC` to the browser-facing Document Server, `NOTEDAWG_OFFICE_DS_INTERNAL` to the server-facing address, and `NOTEDAWG_OFFICE_SELF` to the callback origin reachable by the Document Server. The deployment helper does not install Canvas, Ollama, or ONLYOFFICE.
