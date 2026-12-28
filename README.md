# V-XN // Vex 3.0

> A tiny astromech companion for Raspberry Pi.

V-XN is a Star Wars–inspired astromech companion for Raspberry Pi. It quietly monitors Home Assistant, tracks system health, reacts to touch and motion, judges the operator's life choices, and occasionally reminds everyone that it's probably DNS.

**Vex 3.0** unifies Vex's native **480×320 SPI astromech faceplate** (`vex2/vex2.py`) with a dark sci-fi industrial **Web Diagnostics Console** (`vex3/`) designed for a **Raspberry Pi 5 (4GB RAM, Debian 13)** driving an **HP E223 1920×1080** primary monitor—while keeping all legacy personality files, OLED scripts, Home Assistant privacy exclusions, and hardware ownership boundaries completely intact.

---

## Architecture Overview

```text
Home Assistant (read-only 1x/min)
   └─▶ vex2/ha_monitor/monitor.py ──▶ vex2/ha_monitor/status.json + awareness_state.json
                                              │ (read-only)          │ (read-only)
                                              ▼                      ▼
  ┌────────────────────────────────────────────┐    ┌───────────────────────────────────────────┐
  │ VEX CORE (vex-core.service → vex2/vex2.py) │    │ DIAGNOSTICS CONSOLE (vex-console.service) │
  │ Sole hardware owner:                       │    │ Localhost-only Flask HUD (127.0.0.1:5000) │
  │ • /dev/fb1 (480x320 SPI faceplate, 8 FPS)  │    │ • Live Pi 5 telemetry (/proc, /sys, vcio) │
  │ • ADS7846 touchscreen (/dev/input/event*)  │    │ • Isolated SIM mode + LIVE mode           │
  │ • ESP32 PIR serial (/dev/serial/by-id/...) │    │ • Read-only HA 4-state reader             │
  │ • Daytime naps & 00:00–07:00 ET standby    │    │ • CSRF + loopback/token command guard     │
  └─────────────────────┬──────────────────────┘    └─────────────────────┬─────────────────────┘
                        │ atomic write (~1s / on event)                   │ read-only + validated cmds
                        ▼                                                 ▼
                  /run/vex/state.json (tmpfs, 0750) ◀──────── /run/vex/commands/ & acks/
```

### Key Guarantees
- **Zero Hardware Contention:** Only `vex-core.service` opens `/dev/fb1`, ADS7846 touch input, and the CP2102 ESP32 serial port. `vex-console.service` does not join `dialout` or `input` and never opens serial or framebuffer devices.
- **Zero microSD Wear & Safe `PrivateTmp` Sharing:** Shared state (`/run/vex/`) lives on RAM-backed `tmpfs` with `0750` ownership, `UMask=0027`, and `RuntimeDirectoryPreserve=yes` on both services so independent restarts never remove `/run/vex`. Because `PrivateTmp=true` only isolates `/tmp` and `/var/tmp`, both services reliably share `/run/vex`.
- **Fail-Safe Independence:** If `vex-console.service` stops, Vex's 8 FPS faceplate, touch reactions, PIR motion, and sleep routines keep running uninterrupted. If `vex-core.service` stops, the diagnostics console stays up displaying live Pi 5 hardware metrics and `CORE: OFFLINE` while disabling core-dependent commands.
- **Physical Override Priority:** Simulated drive controls (`AUTONOMOUS`/`MANUAL`) and restraining bolt interlocks are explicitly labeled `SIMULATED`; future physical manual control always overrides autonomous movement independently of the web console.
- **Read-Only Home Assistant & Privacy:** Reads only local `vex2/ha_monitor/status.json` and `awareness_state.json`, respects `VEX_ENABLE_HA` (default `true`), distinguishes `CONNECTED` / `STALE` / `DISCONNECTED` / `DISABLED`, and excludes bedrooms, cameras, smoke, CO, and safety nodes.

---

## Migrating Safely from Vex 2.0 (Side-by-Side, Non-Destructive)

Do **not** overwrite your working Vex 2.0 directory. Deploy Vex 3.0 alongside it so you can verify everything and roll back in seconds:

1. **Leave your existing Vex 2.0 folder untouched** (e.g., `~/V-XN`).
2. **Clone Vex 3.0 into a separate directory** (e.g., `~/V-XN-3.0`):
   ```bash
   git clone -b vex-3.0 https://github.com/jorakvoss/V-XN.git ~/V-XN-3.0
   cd ~/V-XN-3.0
   ```
3. **Preserve your existing Home Assistant token:** Your read-only HA token remains at `~/.config/vex/ha_token` (`chmod 600 ~/.config/vex/ha_token`)—no credentials live inside the repository.
4. **Stage-test the console first (while Vex 2.0 keeps running):**
   - Start `vex3/app.py` in `SIM` mode on an alternate port (e.g., `--port 5050 --mode simulated`) to verify the 1920×1080 HP E223 UI without touching hardware or stopping Vex 2.0.
5. **Cut over cleanly:** Stop your existing Vex 2.0 process/service (remember only one process may own `/dev/fb1` and the ESP32 serial port at a time), then enable `vex-core.service` and `vex-console.service`.

---

## Step-by-Step Installation (Raspberry Pi 5 · 4GB · Debian 13)

### 1. System Packages & Hardware Requirements
Ensure Python, `venv`, Pillow, `pyserial`, `requests`, DejaVu fonts (used by `vex2/vex2.py`), and optional Pi firmware utilities (`vcgencmd`) are installed:
```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-pil python3-serial python3-requests fonts-dejavu-core curl
# Optional: enables live 5V undervoltage/throttling hex bitmask decoding via vcgencmd
sudo apt install -y raspi-utils
# Optional: for HP E223 1920x1080 kiosk mode
sudo apt install -y chromium
```

Required Raspberry Pi hardware interfaces & Linux groups:
- **Vex Core (`vex-core.service`):** `dialout` (CP2102 ESP32 serial `/dev/serial/by-id/...`), `input` (ADS7846 touch `/dev/input/event*`), and `video` (SPI framebuffer `/dev/fb1`).
- **Diagnostics Console (`vex-console.service`):** `video` only (optional read-only `/dev/vcio` for `vcgencmd`); deliberately excluded from `dialout` and `input`.

### 2. Create an Isolated Virtual Environment for the Console (`vex3/`)
Keeping Flask in `vex3/.venv` leaves your system Python and Vex 2.0 dependencies completely untouched:
```bash
cd ~/V-XN-3.0
python3 -m venv vex3/.venv
vex3/.venv/bin/pip install --upgrade pip
vex3/.venv/bin/pip install -r vex3/requirements.txt
```

### 3. Run the Local Regression Suite
Verify all modules before enabling services:
```bash
cd ~/V-XN-3.0
python3 -m unittest discover -s tests -v
```

### 4. Configure Secure Shared-State Permissions (`/run/vex`)
Copy the `tmpfiles.d` config and replace `pi` with your Pi username/group if different:
```bash
sudo cp ~/V-XN-3.0/vex3/deploy/vex-tmpfiles.conf /etc/tmpfiles.d/vex.conf
sudo nano /etc/tmpfiles.d/vex.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/vex.conf
ls -ld /run/vex   # Expect: drwxr-x--- ... pi pi /run/vex
```

### 5. Install Separate `systemd` Services
Copy both service units, verify `User=`, `Group=`, and `/home/pi/V-XN-3.0` paths, then reload systemd:
```bash
sudo cp ~/V-XN-3.0/vex3/deploy/vex-core.service /etc/systemd/system/vex-core.service
sudo cp ~/V-XN-3.0/vex3/deploy/vex-console.service /etc/systemd/system/vex-console.service
sudo nano /etc/systemd/system/vex-core.service
sudo nano /etc/systemd/system/vex-console.service

sudo systemctl daemon-reload
sudo systemctl enable --now vex-core.service
sudo systemctl enable --now vex-console.service
```

### 6. Home Assistant Monitoring (Preserve Existing Setup)
- **Side-by-side read-only access without modifying Vex 2.0:** Set `VEX_HA_STATUS_FILE=/home/pi/V-XN/vex2/ha_monitor/status.json` and `VEX_HA_MEMORY_FILE=/home/pi/V-XN/vex2/ha_monitor/awareness_state.json` in `vex-console.service` so the Vex 3.0 console reads your existing Vex 2.0 HA snapshots directly with zero modifications to your Vex 2.0 cron/timer.
- **Or install the optional included timer** (for standalone Vex 3.0 snapshots inside `~/V-XN-3.0/vex2/ha_monitor/`):
  ```bash
  sudo cp ~/V-XN-3.0/vex3/deploy/vex-ha-monitor.service /etc/systemd/system/
  sudo cp ~/V-XN-3.0/vex3/deploy/vex-ha-monitor.timer /etc/systemd/system/
  sudo nano /etc/systemd/system/vex-ha-monitor.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now vex-ha-monitor.timer
  ```
- To intentionally disable HA reading in the console (showing `HOME ASSISTANT: DISABLED`), set `Environment="VEX_ENABLE_HA=false"` in `vex-console.service`.

---

## Configuration Reference

| Variable / CLI Flag | Default | Description |
| :--- | :--- | :--- |
| `VEX_HOST` / `--host` | `127.0.0.1` | Bind address (**localhost-only by default**). Set to `0.0.0.0` only if you want read-only LAN viewing. |
| `VEX_PORT` / `--port` | `5000` | HTTP port for the diagnostics console. |
| `VEX_MODE` / `--mode` | `simulated` (`live` in systemd unit) | Initial telemetry mode (`simulated` or `live`). |
| `VEX_ENABLE_HA` | `true` | Read local HA snapshot (`true`) or report `DISABLED` (`false`). |
| `VEX_HA_STATUS_FILE` | `vex2/ha_monitor/status.json` | Optional read-only path override for side-by-side Vex 2.0 HA snapshot access. |
| `VEX_HA_MEMORY_FILE` | `vex2/ha_monitor/awareness_state.json` | Optional read-only path override for side-by-side HA awareness state. |
| `VEX_STATE_DIR` / `--state-dir` | `/run/vex` (fallback `/tmp/vex`) | RAM-backed shared state directory. |
| `VEX_COMMAND_TOKEN` | *(unset)* | Optional shared token (or store in `~/.config/vex/command_token` mode `0600`) for authorized remote `POST` commands via `X-Vex-Token` or `Authorization: Bearer`. |
| `VEX_REQUIRE_TOKEN_LOCAL` | `false` | Set to `true` to require the command token even from `127.0.0.1`. |
| `VEX_ALLOW_LAN_COMMANDS` | `false` | Leave `false` unless explicitly permitting unauthenticated LAN commands (cross-origin browser requests are still blocked). |

---

## Optional: 1920×1080 Chromium Kiosk Setup (HP E223 Primary Monitor)

The native **480×320 SPI `/dev/fb1` faceplate** continues running independently via `vex-core.service`. To launch the web diagnostics console fullscreen on the **HP E223 (1920×1080)**:

```bash
chmod +x ~/V-XN-3.0/vex3/deploy/start-kiosk-1080p.sh
~/V-XN-3.0/vex3/deploy/start-kiosk-1080p.sh
```

**Auto-start on Debian 13 Wayland (`labwc`):**
Add to `~/.config/labwc/autostart`:
```bash
/home/pi/V-XN-3.0/vex3/deploy/start-kiosk-1080p.sh &
```

**Or auto-start via XDG Desktop Entry (X11 / desktop sessions):**
```bash
mkdir -p ~/.config/autostart
cp ~/V-XN-3.0/vex3/deploy/vex-kiosk-1080p.desktop ~/.config/autostart/
nano ~/.config/autostart/vex-kiosk-1080p.desktop   # verify user path
```

*(Browser preview of the 480×320 responsive web mode remains available on desktop via the top-right **480×320** button or `http://127.0.0.1:5000/?mode=touch`.)*

---

## Verification Checklist

1. **Check both services are active:**
   ```bash
   systemctl status vex-core.service vex-console.service --no-pager
   ```
2. **Verify localhost-only binding:**
   ```bash
   ss -tlnp | grep 5000   # Expect 127.0.0.1:5000
   ```
3. **Verify shared state file permissions and freshness:**
   ```bash
   ls -la /run/vex
   cat /run/vex/state.json | head -n 30
   ```
4. **Verify console health and live telemetry:**
   ```bash
   curl -sS http://127.0.0.1:5000/api/health
   ```
   Confirm `"mode": "live"`, `"core_status": "ONLINE"`, and `"home_assistant_status"` is `CONNECTED` / `STALE` / `DISCONNECTED` / `DISABLED` as expected.
5. **Verify command acknowledgment and cross-origin protection:**
   ```bash
   # Same-origin local ping should return HTTP 200 with ACK: EXECUTED (or DEFERRED_OVERNIGHT 00:00–07:00 ET)
   curl -sS -X POST http://127.0.0.1:5000/api/command \
     -H 'Content-Type: application/json' \
     -d '{"action":"ping","payload":{}}' | head -c 300

   # Cross-origin browser request must be rejected with HTTP 403 FORBIDDEN
   curl -i -sS -X POST http://127.0.0.1:5000/api/command \
     -H 'Content-Type: application/json' \
     -H 'Origin: https://evil.example' \
     -d '{"action":"ping","payload":{}}' | head -n 10
   ```
6. **Verify restraining bolt sync:** Click **ENGAGE BOLT** on the HP E223 console (during daytime hours) and confirm `ACK: EXECUTED`, narrowed glaring irises + `"VEX // BOLT ENGAGED"` on the 480×320 SPI faceplate, and `BELLIGERENT` mood on the web console.

---

## Monitoring Commands (CPU, Memory, Cooling, Throttling & Logs)

```bash
# Live CPU & RAM usage for Vex Core, Diagnostics Console, and Chromium
ps -eo pid,ppid,cmd,%cpu,%mem,rss --sort=-%cpu | grep -E 'vex2\.py|vex3/app\.py|chromium|PID'

# System-wide memory & load
free -h && uptime

# Raspberry Pi 5 core temperature, CPU clock, and undervoltage/throttling bitmask (0x0 = healthy)
vcgencmd measure_temp
vcgencmd measure_clock arm
vcgencmd get_throttled

# Active Cooler fan RPM & PWM cooling state (if Pi 5 Active Cooler is installed)
cat /sys/class/hwmon/hwmon*/fan*_input 2>/dev/null || echo "No fan RPM sensor"
cat /sys/class/thermal/cooling_device*/cur_state 2>/dev/null || true

# Service logs (live follow)
journalctl -u vex-core.service -u vex-console.service -f

# Recent errors only
journalctl -u vex-core.service -u vex-console.service -p warning --since "1 hour ago"
```

---

## Rollback to Vex 2.0

Because your original Vex 2.0 directory was never modified, rollback takes under a minute:

```bash
# 1. Stop and disable Vex 3.0 services
sudo systemctl disable --now vex-console.service vex-core.service

# 2. (Optional) Disable Vex 3.0 HA timer if installed
sudo systemctl disable --now vex-ha-monitor.timer 2>/dev/null || true

# 3. Remove optional kiosk autostart entry if added
rm -f ~/.config/autostart/vex-kiosk-1080p.desktop

# 4. Restart your original Vex 2.0 service or script (e.g., from ~/V-XN)
# sudo systemctl enable --now <your-original-vex2-service>
```

---

## Project Layout

```text
V-XN/
├── data/
│   ├── messages.json                    # Preserved v1 personality data
│   └── messages_m0_4.json               # Preserved Vex 2.0/3.0 personality & chirps (read-only)
├── vex2/
│   ├── vex2.py                          # Native 480x320 SPI faceplate, touch, serial motion & Vex 3.0 state publisher
│   ├── vex2_display_astromech_approved.py # Preserved RGB565 /dev/fb1 framebuffer driver
│   ├── ha_awareness.py                  # Preserved read-only HA interpreter & privacy exclusions
│   └── ha_monitor/monitor.py            # Preserved read-only HA snapshot collector
├── vex3/
│   ├── app.py                           # Flask diagnostics server (localhost-only by default)
│   ├── auth.py                          # Browser-origin CSRF + loopback/token command guard
│   ├── engine.py                        # Dual-mode LIVE/SIM diagnostics engine
│   ├── ha_reader.py                     # 4-state read-only HA snapshot reader (VEX_ENABLE_HA)
│   ├── hardware.py                      # Read-only Pi 5 / Debian 13 hardware & sensor collector
│   ├── personality_bridge.py            # Read-only bridge over messages_m0_4.json + chirps
│   ├── state_bus.py                     # Atomic tmpfs state bus, replay-protected command queue & acks
│   ├── requirements.txt                 # Isolated Flask dependency
│   ├── templates/ & static/             # Dark sci-fi HUD (1920x1080, mobile & 480x320)
│   └── deploy/                          # Separate systemd units, tmpfiles.d & 1080p Chromium kiosk scripts
└── tests/                               # Complete Phase 1–5 unit, security, regression & E2E test suite
```

This is the Way.
