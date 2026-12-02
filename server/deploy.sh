#!/usr/bin/env bash
# deploy.sh - build the NoteDawg PWA and ship everything to the Mac mini.
#
# Run FROM THE LAPTOP, from the notedawg repo root:
#   bash server/deploy.sh
#
# What it does, in order:
#   1. npm build of web/ -> web/dist
#   2. web/dist -> mini:~/notedawg/dist (staged as dist.new, then atomic swap)
#   3. server.py + seed_classes.json -> mini:~/notedawg/
#   4. ensures ~/.notedawg/token exists on the mini (generates one if missing)
#   5. installs + (re)starts the launchd agent ai.koda.notedawg
#   6. optionally configure Tailscale Serve on the remote Mac
#   7. check the remote loopback API and an optional client-facing URL

set -euo pipefail

MINI="${NOTEDAWG_SSH_HOST:-localhost}"
HEALTH_URL="${NOTEDAWG_HEALTH_URL:-}"
ENABLE_TAILSCALE="${NOTEDAWG_TAILSCALE_SERVE:-0}"
TS_BIN="/Applications/Tailscale.app/Contents/MacOS/Tailscale"

echo "==> [1/7] Building web app (npm --prefix web run build)"
npm --prefix web run build
if [ ! -f web/dist/index.html ]; then
    echo "ERROR: web/dist/index.html missing after build" >&2
    exit 1
fi
# Stamp the service worker cache version per deploy so every ship invalidates
# the previous app-shell cache on clients (the source stays "v1" for dev).
BUILD_ID="v$(date +%Y%m%d%H%M%S)"
sed -i.bak "s/const VERSION = \"v1\";/const VERSION = \"$BUILD_ID\";/" web/dist/sw.js && rm -f web/dist/sw.js.bak
echo "    sw.js cache version: $BUILD_ID"

echo "==> [2/7] Shipping dist to $MINI (staged swap)"
ssh "$MINI" 'mkdir -p ~/notedawg && rm -rf ~/notedawg/dist.new'
scp -rq web/dist "$MINI:notedawg/dist.new"
ssh "$MINI" 'cd ~/notedawg && rm -rf dist.old && { [ ! -d dist ] || mv dist dist.old; } && mv dist.new dist && rm -rf dist.old'

echo "==> [3/7] Shipping server.py + seed_classes.json"
scp -q server/server.py server/seed_classes.json "$MINI:notedawg/"

echo "==> [4/7] Ensuring ~/.notedawg/token exists on the mini"
ssh "$MINI" '
    mkdir -p ~/.notedawg && chmod 700 ~/.notedawg
    if [ ! -s ~/.notedawg/token ]; then
        /usr/bin/python3 -c "import secrets; print(secrets.token_urlsafe(32))" > ~/.notedawg/token
        chmod 600 ~/.notedawg/token
        echo "generated a NEW token"
    fi
'

echo "==> [5/7] Installing launchd agent"
ssh "$MINI" 'mkdir -p ~/Library/LaunchAgents ~/Library/Logs'
scp -q server/ai.koda.notedawg.plist "$MINI:Library/LaunchAgents/"
# bootstrap loads it the first time; on redeploys it is already loaded, so
# kickstart -k restarts the running server with the fresh files instead
ssh "$MINI" 'launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.koda.notedawg.plist 2>/dev/null || launchctl kickstart -k gui/$(id -u)/ai.koda.notedawg'

if [ "$ENABLE_TAILSCALE" = "1" ]; then
    echo "==> [6/7] Setting up private Tailscale Serve on port 8443"
    ssh "$MINI" "$TS_BIN serve --bg --https=8443 http://127.0.0.1:8090"
else
    echo "==> [6/7] Skipping Tailscale Serve"
fi

echo "==> [7/7] Health check"
ssh "$MINI" 'curl -fsS --retry 4 --retry-connrefused --retry-delay 1 --max-time 15 http://127.0.0.1:8090/api/health'
echo
if [ -n "$HEALTH_URL" ]; then
    curl -fsS --max-time 15 "$HEALTH_URL"
    echo
fi
echo "Deploy OK"
