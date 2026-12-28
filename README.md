# V-XN // Vex 3.1

> A tiny astromech companion for Raspberry Pi.

V-XN is a Star Wars–inspired astromech companion for Raspberry Pi. It quietly monitors Home Assistant, tracks system health, reacts to touch and motion, spars playfully with the operator, judges questionable engineering choices, and occasionally reminds everyone that it's probably DNS.

**Vex 3.1** builds on the unified **Vex 3.0** core and diagnostics HUD (`vex2/vex2.py` + `vex3/`) designed for a **Raspberry Pi 5 (4GB RAM, Debian 13)** driving an **HP E223 1920×1080** primary monitor and a native **480×320 SPI faceplate**, adding:
- A local-first, RAM-only **Conversation Engine** (`vex3/conversation.py`) grounded in real live telemetry and permitted Home Assistant awareness data (zero fabrication on stale/unavailable sensors).
- Synchronized conversational replies, turn IDs, chirps, pagination, and iris expressions on the **native 480×320 SPI faceplate** via `/run/vex`.
- An optional, independent **Restricted Vocalizer** (`vex3/vocalizer.py`) that speaks intentional replies through a local-only Home Assistant webhook locked to a single fixed `assist_satellite.announce` (`preannounce: false`) Echo Dot target.
- A responsive **Conversation** panel in the diagnostics console (1920×1080, mobile, and 480×320 `03 CHAT` tab) kept cleanly separate from the rolling 100-event **System Event Log**.

> **Roadmap Note:** **Phase 6A** (`Hey Vex` wake-word voice-input routing) and **Phase 6B** (optional external AI conversation provider) are intentionally deferred until VEX 3.1 has been deployed and validated on the physical Raspberry Pi 5.

---

## Architecture Overview

```text
Home Assistant (read-only 1x/min)
   └─▶ vex2/ha_monitor/monitor.py ──▶ vex2/ha_monitor/status.json + awareness_state.json
                                              │ (read-only)          │ (read-only)
                                              ▼                      ▼
  ┌────────────────────────────────────────────┐    ┌───────────────────────────────────────────┐
  │ VEX CORE (vex-core.service → vex2/vex2.py) │    │ DIAGNOSTICS CONSOLE (vex-console.service) │
  │ Sole hardware owner (NEVER run 2 copies!): │    │ Localhost-only Flask HUD (127.0.0.1:5000) │
  │ • /dev/fb1 (480x320 SPI faceplate, 8 FPS)  │    │ • Live Pi 5 telemetry (/proc, /sys, vcio) │
  │ • ADS7846 touchscreen (/dev/input/event*)  │    │ • Isolated SIM mode + LIVE mode           │
  │ • ESP32 PIR serial (/dev/serial/by-id/...) │    │ • Read-only HA 4-state reader             │
  │ • Daytime naps & 00:00–07:00 ET standby    │    │ • Local RAM-only ConversationEngine       │
  │ • display_reply sync, pagination & irises  │    │ • CSRF + loopback/token + rate-limit guard│
  └─────────────────────┬──────────────────────┘    └──────────┬────────────────────┬───────────┘
                        │ atomic write (~1s / on event)        │ read-only + cmds   │ async bounded queue
                        ▼                                      ▼                    ▼
                  /run/vex/state.json (tmpfs, 0750) ◀── /run/vex/commands/    RestrictedVocalizer
                                                                                    │ POST /api/webhook/<id>
                                                                                    │ (local_only, shared secret)
                                                                                    ▼
                                                                      HA Restricted Automation
                                                                      • Fixed assist_satellite.announce
                                                                      • preannounce: false, mode: single
                                                                      • trace.stored_traces: 0
                                                                                    ▼
                                                                           Rooted Echo Dot Gen 2
```

### Key Guarantees
- **Zero Hardware Contention:** Only one `vex-core.service` instance may run at a time, and only `vex-core.service` opens `/dev/fb1`, ADS7846 touch input, and the CP2102 ESP32 serial port. `vex-console.service` does not join `dialout` or `input` and never opens serial or framebuffer devices.
- **Zero microSD Wear & Bounded RAM:** Shared state (`/run/vex/`) lives on RAM-backed `tmpfs` (`0750`, `UMask=0027`, `RuntimeDirectoryPreserve=yes` on both services so independent restarts never delete `/run/vex`; `PrivateTmp=true` isolates only `/tmp` and `/var/tmp`). Conversation history is strictly RAM-only (capped at **10 turns**), System Event Log is strictly RAM-only (rolling **100 events**), and vocalizer request history is bounded (**50 records**, queue maxsize **3**). VEX 3.1 writes **zero** persistent conversation logs or databases to disk.
- **Fail-Safe Independence:** Network errors, speech timeouts, or Home Assistant outages never block `vex2.py`'s 8 FPS animation loop and never prevent textual replies in the diagnostics console. If `vex-core.service` stops, the console continues serving live Pi 5 hardware metrics and text-only Q&A (`FP: CORE OFFLINE`) while disabling core-dependent commands.
- **Honest Delivery & Duplicate Prevention:** HTTP `2xx` from Home Assistant is reported as `ACCEPTED_BY_HA` (`HA ACCEPTED`, `playback_confirmed: false`) rather than falsely claiming confirmed audio playback. Ambiguous HTTP timeouts (`TIMEOUT_AMBIGUOUS`) are **never** automatically retried and engage an extended dedupe/cooldown window to prevent duplicate speech.
- **Overnight Standby & Daytime Naps:** During overnight standby (`00:00–07:00 America/New_York`), conversational questions receive silent web replies while `/dev/fb1` stays dark, the Echo Dot stays muted, and speech is **never queued** for morning playback. During daytime naps, intentional questions wake Vex cleanly.
- **Physical Override & Read-Only HA Privacy:** Simulated drive controls and restraining bolt interlocks remain explicitly labeled `SIMULATED`; future physical manual control always outranks autonomous movement. The Home Assistant monitor remains strictly read-only, respects `VEX_ENABLE_HA` (default `true`), distinguishes `CONNECTED` / `STALE` / `DISCONNECTED` / `DISABLED`, and excludes bedrooms, cameras, smoke, CO, and safety nodes.

---

## Side-by-Side Installation (Preserving Production VEX 3.0)

Do **not** overwrite your working production **VEX 3.0** (`~/V-XN-3.0`) or legacy **Vex 2.0** (`~/V-XN`) directory. Install VEX 3.1 side-by-side so you can test safely and roll back in under a minute:

1. **Leave existing directories untouched** (`~/V-XN-3.0` and any legacy `~/V-XN`).
2. **Back up your active VEX 3.0 systemd units** for instant rollback:
   ```bash
   mkdir -p ~/.config/vex/backup-vex30
   sudo cp /etc/systemd/system/vex-core.service ~/.config/vex/backup-vex30/
   sudo cp /etc/systemd/system/vex-console.service ~/.config/vex/backup-vex30/
   ```
3. **Clone VEX 3.1 into a separate directory (`~/V-XN-3.1`):**
   ```bash
   git clone -b vex-3.1 https://github.com/jorakvoss/V-XN.git ~/V-XN-3.1
   cd ~/V-XN-3.1
   ```
4. **Create an isolated virtual environment for the VEX 3.1 console:**
   ```bash
   python3 -m venv vex3/.venv
   vex3/.venv/bin/pip install --upgrade pip
   vex3/.venv/bin/pip install -r vex3/requirements.txt
   ```
5. **Run the complete regression suite locally before touching services:**
   - **Using system Python (recommended on Pi 5 with `python3-pil`, `python3-serial`, and `fonts-dejavu-core` installed via `apt`):**
     ```bash
     cd ~/V-XN-3.1
     python3 -m unittest discover -s tests -v
     ```
   - **Or running inside `vex3/.venv` (isolated venv without `--system-site-packages`):** install [`requirements-test.txt`](requirements-test.txt) (adds `Pillow` and `pyserial` alongside `Flask` so Vex Core tests can run inside the venv):
     ```bash
     cd ~/V-XN-3.1
     vex3/.venv/bin/pip install -r requirements-test.txt
     vex3/.venv/bin/python -m unittest discover -s tests -v
     ```
6. **Optional non-disruptive stage test (while VEX 3.0 stays live):**
   - Start `vex3/app.py` in isolated `simulated` mode on an alternate port (never touches `/run/vex`, hardware, or speech):
     ```bash
     ~/V-XN-3.1/vex3/.venv/bin/python ~/V-XN-3.1/vex3/app.py --host 127.0.0.1 --port 5050 --mode simulated
     ```
   - Open `http://127.0.0.1:5050/` to preview the updated UI, then press `Ctrl+C` to stop the staging server.
7. **Cut over cleanly (one core instance at a time!):**
   - Stop the running VEX 3.0 services **before** starting VEX 3.1 so two `vex-core` processes never compete for `/dev/fb1`, ADS7846 touch, or ESP32 serial:
     ```bash
     sudo systemctl stop vex-console.service vex-core.service
     ```
   - Verify no legacy or duplicate core process is running:
     ```bash
     pgrep -af 'vex2\.py|vex3/app\.py' || echo "Clean — no active VEX processes"
     ```
   - Install/update the systemd units to point at `/home/<your-user>/V-XN-3.1` (preserve your existing `User=`, `Group=`, and any `VEX_HA_STATUS_FILE` / `VEX_HA_MEMORY_FILE` paths):
     ```bash
     sudo cp ~/V-XN-3.1/vex3/deploy/vex-core.service /etc/systemd/system/vex-core.service
     sudo cp ~/V-XN-3.1/vex3/deploy/vex-console.service /etc/systemd/system/vex-console.service
     sudo nano /etc/systemd/system/vex-core.service
     sudo nano /etc/systemd/system/vex-console.service

     sudo systemctl daemon-reload
     sudo systemctl enable --now vex-core.service
     sudo systemctl enable --now vex-console.service
     ```

*(First-time Raspberry Pi 5 installations also need the system packages and `/etc/tmpfiles.d/vex.conf` below.)*

### System Packages, Groups & `/run/vex` (First-Time Setup)
```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-pil python3-serial python3-requests fonts-dejavu-core curl
sudo apt install -y raspi-utils   # Optional: live undervoltage/throttling via vcgencmd
sudo apt install -y chromium      # Optional: HP E223 1920x1080 kiosk mode

sudo cp ~/V-XN-3.1/vex3/deploy/vex-tmpfiles.conf /etc/tmpfiles.d/vex.conf
sudo nano /etc/tmpfiles.d/vex.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/vex.conf
ls -ld /run/vex   # Expect: drwxr-x--- ... <user> <group> /run/vex
```

Linux group boundaries:
- **`vex-core.service`:** `dialout`, `input`, `video` (sole owner of CP2102 ESP32 serial, ADS7846 touch, `/dev/fb1`).
- **`vex-console.service`:** `video` only (optional read-only `/dev/vcio` for `vcgencmd`); excluded from `dialout` and `input`.

### Preserving Read-Only Home Assistant Monitoring
- Your existing read-only HA token remains outside Git at `~/.config/vex/ha_token` (`chmod 600`).
- If your existing VEX 3.0 or Vex 2.0 cron/timer already updates `status.json` and `awareness_state.json`, keep it running and set `VEX_HA_STATUS_FILE` and `VEX_HA_MEMORY_FILE` in `vex-console.service` to read those existing files read-only.
- Or install the included timer (`vex3/deploy/vex-ha-monitor.service` + `vex-ha-monitor.timer`) pointing at `~/V-XN-3.1/vex2/ha_monitor/monitor.py`.

---

## Secure Echo Dot Vocalizer Setup (Local-Only HA Webhook — Recommended)

VEX 3.1 keeps speech completely independent of the read-only Home Assistant monitor. The recommended production transport is a **local-only Home Assistant webhook automation** (`ha_webhook`) so no unrestricted HA API token lives on the Raspberry Pi and Home Assistant itself enforces the single permitted action (`assist_satellite.announce`, `preannounce: false`) and single fixed Echo Dot satellite target.

### 1. Generate Strong Random Webhook ID & Shared Secret on the Pi 5
Never store real secrets, entity IDs, or LAN IPs inside Git. Keep all local credentials under `~/.config/vex/` with strict permissions:
```bash
mkdir -p ~/.config/vex
chmod 700 ~/.config/vex

# Generate two independent random 32-byte URL-safe values:
WEBHOOK_ID="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
VOC_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

printf '%s\n' "$VOC_SECRET" > ~/.config/vex/ha_vocalizer_secret
chmod 600 ~/.config/vex/ha_vocalizer_secret

echo "Copy these two values into Home Assistant secrets.yaml:"
echo "  vex_vocalizer_webhook_id: $WEBHOOK_ID"
echo "  vex_vocalizer_secret: $VOC_SECRET"
```

### 2. Create `~/.config/vex/vocalizer.json` Outside the Repository
Copy the template and edit with your local Home Assistant LAN URL and generated `webhook_id` (leave `satellite_entity_id` and `token_file` unused for `ha_webhook`):
```bash
cp ~/V-XN-3.1/vex3/deploy/vocalizer.example.json ~/.config/vex/vocalizer.json
chmod 600 ~/.config/vex/vocalizer.json
nano ~/.config/vex/vocalizer.json
```
Set `"enabled": true`, `"transport": "ha_webhook"`, `"ha_url": "http://<your-ha-lan-ip>:8123"`, `"webhook_id": "<your-generated-webhook-id>"`, and `"secret_file": "~/.config/vex/ha_vocalizer_secret"`. Verify permissions:
```bash
ls -la ~/.config/vex/
# Expect: drwx------ ~/.config/vex
#         -rw------- vocalizer.json
#         -rw------- ha_vocalizer_secret
```

### 3. Add the Restricted Automation in Home Assistant
1. Add both generated values to Home Assistant `secrets.yaml`:
   ```yaml
   vex_vocalizer_webhook_id: "<your-generated-webhook-id>"
   vex_vocalizer_secret: "<your-generated-shared-secret>"
   ```
2. Create the automation from [`vex3/deploy/ha_vocalizer_automation.example.yaml`](vex3/deploy/ha_vocalizer_automation.example.yaml), replacing `assist_satellite.<your_echo_dot_entity>` with your Echo Dot's Assist Satellite entity ID inside Home Assistant only.
3. Restart `vex-console.service` (`sudo systemctl restart vex-console.service`) so it loads `~/.config/vex/vocalizer.json`.

### 4. Home Assistant Trace & Log Retention Considerations
Because the webhook JSON body contains both `message` and `secret`, prevent Home Assistant from retaining unnecessary copies:
- **Disable automation traces:** The template sets `trace: { stored_traces: 0 }` so Home Assistant does not save `trigger.json` (conversation text or shared secret) in automation debug traces.
- **Avoid debug webhook logging:** Do not set `homeassistant.components.webhook` or `homeassistant.components.automation` to `debug` in `configuration.yaml`.
- **Optional recorder/logbook exclusion:** To omit trigger timestamps from HA history as well, exclude `automation.vex_3_1_restricted_vocalizer_announce` under `recorder.exclude.entities` and `logbook.exclude.entities` in `configuration.yaml`.
- **No vocalizer required:** If `~/.config/vex/vocalizer.json` is absent or `"enabled": false`, VEX 3.1 runs cleanly in text-only mode (`SPEECH: DISABLED`, `SPEAK N/A`).

---

## Configuration Reference

| Variable / CLI Flag | Default | Description |
| :--- | :--- | :--- |
| `VEX_HOST` / `--host` | `127.0.0.1` | Bind address (**localhost-only by default**). |
| `VEX_PORT` / `--port` | `5000` | HTTP port for the diagnostics console. |
| `VEX_MODE` / `--mode` | `simulated` (`live` in systemd unit) | Initial telemetry mode (`simulated` or `live`). |
| `VEX_ENABLE_HA` | `true` | Read local HA snapshot (`true`) or report `DISABLED` (`false`). |
| `VEX_HA_STATUS_FILE` | `vex2/ha_monitor/status.json` | Optional read-only path override for side-by-side HA snapshot access. |
| `VEX_HA_MEMORY_FILE` | `vex2/ha_monitor/awareness_state.json` | Optional read-only path override for side-by-side HA awareness state. |
| `VEX_STATE_DIR` / `--state-dir` | `/run/vex` (fallback `/tmp/vex`) | RAM-backed shared state directory. |
| `VEX_VOCALIZER_CONFIG` | `~/.config/vex/vocalizer.json` | Optional path override for external local vocalizer config. |
| `VEX_ENABLE_SPEECH` | *(uses config)* | Global kill-switch: set `false` to force vocalizer `DISABLED` regardless of config file. |
| `VEX_VOCALIZER_SECRET` | *(reads `secret_file`)* | Optional env override for webhook shared secret (prefer `chmod 600` file). |
| `VEX_VOCALIZER_TOKEN` | *(reads `token_file`)* | Optional fallback token (only used if `transport` is `ha_service`; `ha_webhook` is recommended). |
| `VEX_COMMAND_TOKEN` | *(unset)* | Optional shared token (or `~/.config/vex/command_token` mode `0600`) for authorized remote commands via `X-Vex-Token` or `Authorization: Bearer`. |
| `VEX_REQUIRE_TOKEN_LOCAL` | `false` | Set `true` to require the command token even from `127.0.0.1`. |
| `VEX_ALLOW_LAN_COMMANDS` | `false` | Leave `false` unless explicitly permitting unauthenticated LAN commands (cross-origin browser requests remain blocked). |

---

## Optional: 1920×1080 Chromium Kiosk Setup (HP E223 Primary Monitor)

The native **480×320 SPI `/dev/fb1` faceplate** runs independently via `vex-core.service`. To launch the diagnostics console fullscreen on the **HP E223 (1920×1080)**:

```bash
chmod +x ~/V-XN-3.1/vex3/deploy/start-kiosk-1080p.sh
~/V-XN-3.1/vex3/deploy/start-kiosk-1080p.sh
```

Update `~/.config/labwc/autostart` (Wayland) or `~/.config/autostart/vex-kiosk-1080p.desktop` (X11) to point at `/home/<your-user>/V-XN-3.1/vex3/deploy/start-kiosk-1080p.sh`.

*(480×320 responsive web preview remains accessible on desktop via the top-right **480×320** button or `http://127.0.0.1:5000/?mode=touch`.)*

---

## Real-Hardware Acceptance Test Checklist (Raspberry Pi 5)

Run these checks on the physical Pi 5 after cutting over to VEX 3.1:

### 1. Services, Localhost Security & Health
```bash
systemctl status vex-core.service vex-console.service --no-pager
ss -tlnp | grep 5000                                 # Expect 127.0.0.1:5000
ls -ld /run/vex && ls -la /run/vex                   # Expect 0750 tmpfs + fresh state.json
curl -sS http://127.0.0.1:5000/api/health            # Expect version "3.1", core_status "ONLINE"
curl -i -sS -X POST http://127.0.0.1:5000/api/conversation/ask \
  -H 'Content-Type: application/json' \
  -H 'Origin: https://evil.example' \
  -d '{"question":"status","speak":false}' | head -n 5  # Expect HTTP 403 FORBIDDEN
```

### 2. HP E223 (1920×1080) Console & Conversation UI
- [ ] Full HUD fits 1920×1080 with zero page scrolling; `CORE: LIVE`, `AWAKE`, and `SPEECH: READY` (or `SPEECH: DISABLED` if speech not yet configured) display accurately.
- [ ] `SPEAK` defaults to **ON** when vocalizer is enabled; clicking toggles cleanly to `SPEAK: OFF` (`SPEECH: MUTED`).
- [ ] Type `"How are your temps?"` and press **Enter** — verify live Pi 5 temperature + cooler RPM reply appears in `CONVERSATION` with `YOU` / `VEX` cards, chirp, expression, turn `#1`, `FP: SYNCED`, and `HA ACCEPTED` (never claiming confirmed playback).
- [ ] Confirm conversational replies do **not** duplicate into `SYSTEM EVENT LOG`.
- [ ] Ask about a privacy-excluded item (e.g., `"Check the bedroom camera"`) — confirm Vex refuses politely without leaking data.

### 3. Native 480×320 SPI Faceplate & Hardware Priority
- [ ] Confirm the typed reply appears immediately on `/dev/fb1` with matching chirp and iris expression (`SMUG` / `AMUSED` / `SUSPICIOUS` / `ANNOYED` / `ALERT`), then smoothly returns to normal loop after reading duration.
- [ ] Submit a long question/reply (e.g., `"Full status report"` or `"Help"`) and confirm clean multi-page pagination on the 480×320 SPI display.
- [ ] Tap the physical ADS7846 touchscreen while a reply is active — confirm physical touch escalates immediately (`VEX // STARTLED`).
- [ ] Trigger ESP32 PIR motion and verify motion indicator + event log still function normally.
- [ ] Engage/disengage the simulated restraining bolt — verify narrowed glare irises + `BELLIGERENT` mood.

### 4. Echo Dot Vocalizer & Failure Resilience
- [ ] With `SPEAK: ON`, ask `"How is Pi-hole?"` — confirm Echo Dot speaks with `preannounce: false` (no chime) and UI displays `HA ACCEPTED`.
- [ ] Toggle `SPEAK: OFF` and ask `"How is CPU?"` — confirm text + faceplate update cleanly with `MUTED` badge and Echo Dot stays silent.
- [ ] Temporarily test an unreachable HA webhook (or stop HA briefly) and ask a question — confirm text reply still returns immediately (`HTTP 200`), SPI faceplate stays smooth at 8 FPS, and UI honestly displays `SPEECH OFFLINE` or `TIMEOUT (NO RETRY)`.

### 5. Daytime Nap Wake
- [ ] Wait until Vex enters a daytime nap (`SLEEPING` on console, closed irises on `/dev/fb1`), then ask an intentional question in the console — confirm Vex wakes immediately, displays the reply on `/dev/fb1`, and responds normally.

### 6. Overnight Standby (`00:00–07:00 America/New_York`)
- [ ] During overnight standby, submit a question in the web console with `SPEAK: ON` — confirm:
  - Text reply appears silently in the web console.
  - Badge reads `FP: NIGHT DARK` and `NIGHT MUTE` (`SPEECH: NIGHT MUTE`).
  - `/dev/fb1` remains completely dark and Echo Dot stays silent.
  - Nothing replays at `07:00` (overnight speech is never queued for later).

### 7. Simulation Mode Isolation
- [ ] Switch console to **SIM**, submit a question, toggle bolt, and ping motion — confirm `FP: SIM` and `SIM MUTED`, Echo Dot stays silent, and `/dev/fb1` + `/run/vex/state.json` remain completely untouched. Switch back to **LIVE**.

### 8. Rolling 100-Event Log & Bounded RAM
- [ ] Confirm `SYSTEM EVENT LOG` stays chronologically ordered (oldest top, newest bottom), caps at `100 EVT`, preserves manual scroll when `AUTO` is paused, and resumes bottom-follow when `AUTO` is re-enabled.
- [ ] Submit >10 conversational questions and confirm `CONVERSATION` stays capped at `10/10` with zero new files created on disk (`find ~/V-XN-3.1 -name '*.db' -o -name '*transcript*'`).

---

## Monitoring Commands (CPU, Memory, Cooling, Throttling & Logs)

```bash
# Live CPU & RSS memory for Vex Core, Diagnostics Console, and Chromium
ps -eo pid,ppid,cmd,%cpu,%mem,rss --sort=-%cpu | grep -E 'vex2\.py|vex3/app\.py|chromium|PID'

# System-wide memory & load
free -h && uptime

# Pi 5 core temperature, CPU clock, and undervoltage/throttling bitmask (0x0 = healthy)
vcgencmd measure_temp
vcgencmd measure_clock arm
vcgencmd get_throttled

# Active Cooler fan RPM & PWM cooling state
cat /sys/class/hwmon/hwmon*/fan*_input 2>/dev/null || echo "No fan RPM sensor"
cat /sys/class/thermal/cooling_device*/cur_state 2>/dev/null || true

# Follow live service logs (verify no secrets or conversation payloads logged)
journalctl -u vex-core.service -u vex-console.service -f
```

---

## Rollback Procedures

### Roll Back from VEX 3.1 to Production VEX 3.0 (Under 60 Seconds)
Because `~/V-XN-3.0` was never modified, rollback simply stops VEX 3.1, restores your backed-up VEX 3.0 systemd units, and starts them:

```bash
# 1. Stop VEX 3.1 services (never run two core instances at once)
sudo systemctl stop vex-console.service vex-core.service

# 2. Restore backed-up VEX 3.0 systemd units (or copy from ~/V-XN-3.0/vex3/deploy/)
sudo cp ~/.config/vex/backup-vex30/vex-core.service /etc/systemd/system/vex-core.service
sudo cp ~/.config/vex/backup-vex30/vex-console.service /etc/systemd/system/vex-console.service

# 3. Reload systemd and restart VEX 3.0
sudo systemctl daemon-reload
sudo systemctl enable --now vex-core.service vex-console.service

# 4. Verify VEX 3.0 is healthy
systemctl status vex-core.service vex-console.service --no-pager
curl -sS http://127.0.0.1:5000/api/health
```
*(Optional: disable or remove the Home Assistant vocalizer automation and revert your kiosk autostart path to `~/V-XN-3.0` if updated.)*

### Roll Back to Legacy Vex 2.0
```bash
sudo systemctl disable --now vex-console.service vex-core.service
sudo systemctl disable --now vex-ha-monitor.timer 2>/dev/null || true
rm -f ~/.config/autostart/vex-kiosk-1080p.desktop
# Restart your original Vex 2.0 service or script from ~/V-XN
```

---

## Project Layout

```text
V-XN/
├── data/
│   ├── messages.json                         # Preserved v1 personality data
│   └── messages_m0_4.json                    # Preserved Vex 2.0/3.0/3.1 personality & chirps (read-only)
├── vex2/
│   ├── vex2.py                               # Native 480x320 SPI faceplate, touch, serial motion & display_reply sync
│   ├── vex2_display_astromech_approved.py    # Preserved RGB565 /dev/fb1 framebuffer driver
│   ├── ha_awareness.py                       # Preserved read-only HA interpreter & privacy exclusions
│   └── ha_monitor/monitor.py                 # Preserved read-only HA snapshot collector
├── vex3/
│   ├── app.py                                # Localhost-only Flask server (telemetry, commands, conversation, vocalizer)
│   ├── auth.py                               # Browser-origin CSRF + loopback/token command guard
│   ├── conversation.py                       # Shared local RAM-only conversation engine & privacy filter
│   ├── engine.py                             # Dual-mode LIVE/SIM diagnostics & conversation orchestrator
│   ├── ha_reader.py                          # 4-state read-only HA snapshot reader (VEX_ENABLE_HA)
│   ├── hardware.py                           # Read-only Pi 5 / Debian 13 hardware & sensor collector
│   ├── personality_bridge.py                 # Read-only bridge over messages_m0_4.json + chirps
│   ├── state_bus.py                          # Atomic tmpfs state bus, replay-protected command queue & acks
│   ├── vocalizer.py                          # Independent restricted async speech adapter (ha_webhook preferred)
│   ├── requirements.txt                      # Isolated Flask runtime dependency for vex-console.service
│   ├── templates/ & static/                  # Dark sci-fi HUD (1920x1080, mobile & 480x320)
│   └── deploy/                               # systemd units, tmpfiles.d, kiosk launcher & HA vocalizer templates
├── requirements-test.txt                     # Complete test dependency set (Flask, Pillow, pyserial) for isolated venv testing
└── tests/                                    # Complete VEX 3.0 + Patch 01 + VEX 3.1 Phase 1–5 test suite
```

This is the Way.
