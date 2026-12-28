#!/usr/bin/env bash
# Optional Chromium kiosk launcher for HP E223 (1920x1080) primary monitor
# Target: Raspberry Pi 5 (4GB RAM) running Debian 13 (Trixie)
# Preserves the native 480x320 SPI /dev/fb1 astromech faceplate completely.

set -euo pipefail

VEX_HOST="${VEX_HOST:-127.0.0.1}"
VEX_PORT="${VEX_PORT:-5000}"
VEX_URL="http://${VEX_HOST}:${VEX_PORT}/"

# Debian 13 packages Chromium as 'chromium'; fall back to 'chromium-browser' if present
BROWSER="$(command -v chromium || command -v chromium-browser || true)"
if [ -z "${BROWSER}" ]; then
  echo "Error: Chromium not found. Install with: sudo apt install chromium" >&2
  exit 1
fi

# Wait up to 15 seconds for the local VEX diagnostics console to accept connections
for _ in $(seq 1 30); do
  if curl -fsS "http://${VEX_HOST}:${VEX_PORT}/api/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

exec "${BROWSER}" \
  --kiosk \
  --window-size=1920,1080 \
  --window-position=0,0 \
  --noerrdialogs \
  --disable-infobars \
  --disable-session-crashed-bubble \
  --disable-features=Translate \
  --check-for-update-interval=31536000 \
  --app="${VEX_URL}"
