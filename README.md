# V-XN // Vex 3.2

> A tiny astromech companion for Raspberry Pi.

V-XN is a Star Wars–inspired astromech companion for Raspberry Pi. It quietly monitors Home Assistant, tracks system health, reacts to touch and motion, spars playfully with the operator, judges questionable engineering choices, and occasionally reminds everyone that it's probably DNS.

**Vex 3.2 (Phase 6A — Hey Vex Voice Input Integration)** builds on **Vex 3.1** (`vex2/vex2.py` + `vex3/`) for a **Raspberry Pi 5 (4GB RAM, Debian 13)** driving an **HP E223 1920×1080** primary monitor, a native **480×320 SPI faceplate**, and a rooted **Echo Dot Gen 2** (`echo-dot-assist` / ESPHome), adding:
- **Spoken `"Hey Vex"` Voice Routing:** Routes spoken questions from Home Assistant's local STT through a dedicated, non-controlling **`vex_conversation`** custom integration (UI Config Flow) into Vex's existing shared `ConversationEngine`.
- **Verified HTTPS Narrow Voice Ingress (`vex3/voice_ingress.py`):** Opt-in, disabled-by-default TLS 1.2+ listener (`https://vex.home.arpa:5001`) with strict Home Assistant source-IP allowlisting, dedicated Bearer token, bounded concurrency/handshake timeouts, and zero plaintext fallback — keeping the full Flask Diagnostics Console strictly localhost-only (`127.0.0.1:5000`).
- **Unified Console & Faceplate Sync:** Spoken (`YOU · VOICE`) and typed (`YOU · TYPED`) turns share the exact same RAM-only 10-turn transcript, live Pi 5 + read-only HA telemetry context, and non-blocking SPI faceplate synchronization.
- **Single-Playback & Acoustic Echo Guard:** Spoken replies return directly through the originating Home Assistant Assist TTS pipeline without invoking the outbound vocalizer webhook (while keeping the typed `SPEAK` toggle and restricted vocalizer webhook intact), paired with conservative acoustic echo suppression and wake-phrase scrubbing.

> **Roadmap Note:** **Phase 6B** (optional external AI-powered natural conversation provider) remains deferred until VEX 3.2 (Phase 6A) has been deployed and validated on the physical Raspberry Pi 5.

---

## Architecture Overview

```text
Home Assistant (read-only 1x/min)                         Rooted Echo Dot Gen 2 ("Hey Vex")
   └─▶ vex2/ha_monitor/monitor.py                            │ 1. Custom wake word + local STT
          │ status.json + awareness_state.json               ▼
          │ (read-only)                       HA Dedicated "Vex" Assist Pipeline
          │                                   • Custom Conversation Agent: vex_conversation
          │                                   • Zero HA device-control permissions
          │                                   • Verified HTTPS (SAN: DNS:vex.home.arpa)
          │                                                  │ POST /api/voice/ask (Bearer token)
          ▼                                                  ▼
┌────────────────────────────────────┐    ┌─────────────────────────────────────────────────────┐
│ VEX CORE (vex-core.service)        │    │ DIAGNOSTICS CONSOLE (vex-console.service)           │
│ Sole hardware owner (NEVER run 2!) │    │ • Flask HUD bound STRICTLY 127.0.0.1:5000           │
│ • /dev/fb1 (480x320 SPI, 8 FPS)    │    │ • Opt-in VoiceIngressServer (TLS 1.2+, port 5001)   │
│ • ADS7846 touch (/dev/input/...)   │    │   - IP-allowlisted to HA host only; no telemetry    │
│ • ESP32 PIR (/dev/serial/by-id/..) │    │ • Shared ConversationEngine + RAM 10-turn history   │
│ • Daytime naps & 00:00–07:00 ET    │    │ • Conservative echo guard & request_id dedupe       │
│ • display_reply pagination & eyes  │    │   ├── voice_assist ──▶ Returns spoken_text to HA    │
└────────────────┬───────────────────┘    │   │                    Assist TTS (single playback) │
                 │ atomic tmpfs (~1s)     │   └── console_text ──▶ RestrictedVocalizer webhook  │
                 ▼                        └──────────────┬────────────────────────┬─────────────┘
          /run/vex/state.json (0750) ◀── /run/vex/commands/                       │ (typed SPEAK)
                                                                                  ▼
                                                                   HA Restricted Vocalizer Webhook
                                                                   (local_only, trace.stored_traces: 0)
```

### Key Guarantees
- **Single-Core Hardware Ownership:** Only one `vex-core.service` instance may ever run at a time, and only `vex-core.service` accesses `/dev/fb1`, ADS7846 touch, and ESP32 CP2102 serial. `vex-console.service` stays isolated (`video` group only) and performs all network I/O outside the 8 FPS animation loop.
- **Localhost-Only Diagnostics Console:** Flask always binds to `127.0.0.1:5000`. The opt-in Voice Ingress listener is **disabled by default**, never exposes the HUD, telemetry, commands, or configuration, requires verified TLS (`tls_enabled: true`, never downgrading to HTTP), enforces an explicit HA source-IP allowlist, and uses a dedicated voice token separate from `ha_token`, `ha_vocalizer_secret`, and `command_token`.
- **Zero microSD Wear & Bounded RAM:** Shared state (`/run/vex/`) lives on RAM-backed `tmpfs` (`0750`, `UMask=0027`, `RuntimeDirectoryPreserve=yes`; `PrivateTmp=true` isolates only `/tmp` and `/var/tmp`). Conversation history is strictly RAM-only (**10 turns**), System Event Log is strictly RAM-only (**100 events**), and vocalizer/voice tracking buffers are bounded with zero persistent conversation databases or logs written to disk.
- **Strict Overnight Silence (`00:00–07:00 America/New_York`) & Simulation Isolation:** During overnight standby or simulation mode, both typed and spoken questions are recorded honestly in the web console while keeping `/dev/fb1` dark (or untouched in SIM), suppressing physical speech playback (`suppress_speech: true`, empty speech payload), and never queuing overnight replies for morning playback.
- **Read-Only HA Monitoring & Privacy Exclusions:** Existing read-only Home Assistant monitoring (`vex2/ha_monitor/monitor.py`, `vex2/ha_awareness.py`, `vex3/ha_reader.py`) and privacy exclusions (bedrooms, cameras, smoke, CO, safety nodes) remain completely intact. `vex_conversation` declares `ConversationEntityFeature(0)` (zero HA device control) and never falls back to HA's general-purpose control agent.

---

## Side-by-Side Installation (Preserving Production VEX 3.1)

Do **not** overwrite your working production **VEX 3.1** (`~/V-XN-3.1`) or earlier **VEX 3.0** (`~/V-XN-3.0`) directories. Deploy VEX 3.2 side-by-side in `~/V-XN-3.2` for clean verification and instant rollback:

1. **Leave `~/V-XN-3.1` untouched** and back up your active VEX 3.1 systemd units:
   ```bash
   mkdir -p ~/.config/vex/backup-vex31
   sudo cp /etc/systemd/system/vex-core.service ~/.config/vex/backup-vex31/
   sudo cp /etc/systemd/system/vex-console.service ~/.config/vex/backup-vex31/
   ```
2. **Clone `vex-3.2` into a separate directory (`~/V-XN-3.2`):**
   ```bash
   git clone -b vex-3.2 https://github.com/jorakvoss/V-XN.git ~/V-XN-3.2
   cd ~/V-XN-3.2
   ```
3. **Create an isolated virtual environment for the VEX 3.2 console:**
   ```bash
   python3 -m venv vex3/.venv
   vex3/.venv/bin/pip install --upgrade pip
   vex3/.venv/bin/pip install -r vex3/requirements.txt
   ```
4. **Run the complete regression suite locally before touching production services:**
   - **Using system Python (recommended on Pi 5 with `python3-pil`, `python3-serial`, and `fonts-dejavu-core` installed via `apt`):**
     ```bash
     cd ~/V-XN-3.2
     python3 -m unittest discover -s tests -v
     ```
   - **Or running inside `vex3/.venv` (isolated venv without `--system-site-packages`):** install [`requirements-test.txt`](requirements-test.txt) (adds `Pillow` and `pyserial` alongside `Flask`):
     ```bash
     cd ~/V-XN-3.2
     vex3/.venv/bin/pip install -r requirements-test.txt
     vex3/.venv/bin/python -m unittest discover -s tests -v
     ```
5. **Optional non-disruptive stage preview (while VEX 3.1 stays live):**
   ```bash
   ~/V-XN-3.2/vex3/.venv/bin/python ~/V-XN-3.2/vex3/app.py --host 127.0.0.1 --port 5050 --mode simulated
   ```
   Open `http://127.0.0.1:5050/` to inspect the VEX 3.2 UI (`VOICE: OFF` while unconfigured), then press `Ctrl+C`.
6. **Configure Voice Ingress TLS, token, and firewall** (see sections below — optional; VEX 3.2 also runs cleanly with voice ingress disabled).
7. **Single-core cutover (NEVER run two `vex-core` instances simultaneously):**
   ```bash
   sudo systemctl stop vex-console.service vex-core.service
   pgrep -af 'vex2\.py|vex3/app\.py' || echo "Clean — no active VEX processes"

   sudo cp ~/V-XN-3.2/vex3/deploy/vex-core.service /etc/systemd/system/vex-core.service
   sudo cp ~/V-XN-3.2/vex3/deploy/vex-console.service /etc/systemd/system/vex-console.service
   sudo nano /etc/systemd/system/vex-core.service      # verify User=, Group=, paths
   sudo nano /etc/systemd/system/vex-console.service   # preserve VEX_HA_STATUS_FILE / VEX_HA_MEMORY_FILE if set

   sudo systemctl daemon-reload
   sudo systemctl enable --now vex-core.service
   sudo systemctl enable --now vex-console.service
   ```

*(First-time Raspberry Pi 5 installations also install system packages and `/etc/tmpfiles.d/vex.conf`:)*
```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-pil python3-serial python3-requests fonts-dejavu-core curl openssl ufw
sudo apt install -y raspi-utils   # Optional: live undervoltage/throttling via vcgencmd
sudo apt install -y chromium      # Optional: HP E223 1920x1080 kiosk mode

sudo cp ~/V-XN-3.2/vex3/deploy/vex-tmpfiles.conf /etc/tmpfiles.d/vex.conf
sudo nano /etc/tmpfiles.d/vex.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/vex.conf
ls -ld /run/vex   # Expect: drwxr-x--- ... <user> <group> /run/vex
```

---

## Verified HTTPS Voice Ingress Setup (`vex.home.arpa`)

All voice ingress credentials, certificates, private keys, and configuration files live strictly outside Git under `~/.config/vex/`.

### 1. Internal DNS (`vex.home.arpa`)
Create a local DNS A-record in Pi-hole (or your LAN router) resolving **`vex.home.arpa`** (RFC 8375 internal home domain) to your Raspberry Pi 5's static LAN IP address. Verify from your Home Assistant host that `vex.home.arpa` resolves cleanly to the Pi 5.

### 2. Generate Dedicated Voice Ingress Token (Separate from All Other Credentials)
Never reuse `ha_token`, `ha_vocalizer_secret`, or `command_token`:
```bash
mkdir -p ~/.config/vex
chmod 700 ~/.config/vex

VOICE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s\n' "$VOICE_TOKEN" > ~/.config/vex/ha_voice_token
chmod 600 ~/.config/vex/ha_voice_token
echo "Save this dedicated voice token for the Home Assistant UI Config Flow:"
echo "  $VOICE_TOKEN"
```

### 3. Generate Local Root CA & Leaf TLS Certificate (`SAN: DNS:vex.home.arpa`)
Issuing a local CA once and signing a renewable leaf certificate with `subjectAltName = DNS:vex.home.arpa` lets Home Assistant verify the server certificate cleanly via `ca_cert_path` and lets you renew the leaf certificate later without reconfiguring Home Assistant:

```bash
mkdir -p ~/.config/vex/tls
chmod 700 ~/.config/vex/tls
cd ~/.config/vex/tls

# 1. Create a local VEX Root CA (valid 10 years; move vex-voice-ca.key OFF the Pi to
#    secure offline storage after signing the leaf certificate below!)
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -nodes -days 3650 \
  -keyout vex-voice-ca.key \
  -out vex-voice-ca.crt \
  -subj "/CN=VEX Local Voice CA" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

# 2. Generate server private key + CSR for vex.home.arpa
openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -nodes \
  -keyout vex-voice.key \
  -out vex-voice.csr \
  -subj "/CN=vex.home.arpa"

# 3. Sign leaf server certificate with explicit DNS:vex.home.arpa SAN (valid 397 days)
cat > vex-voice-ext.cnf <<'EOF'
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:vex.home.arpa
EOF

openssl x509 -req -in vex-voice.csr \
  -CA vex-voice-ca.crt -CAkey vex-voice-ca.key -CAcreateserial \
  -out vex-voice.crt -days 397 -sha256 \
  -extfile vex-voice-ext.cnf

# 4. Enforce strict permissions, clean temporary CSR/cnf, and verify chain + SAN
rm -f vex-voice.csr vex-voice-ext.cnf
chmod 600 vex-voice-ca.key vex-voice.key
chmod 644 vex-voice-ca.crt vex-voice.crt
openssl verify -CAfile vex-voice-ca.crt vex-voice.crt
openssl x509 -in vex-voice.crt -noout -subject -ext subjectAltName -dates

# 5. Recommended PKI hardening: move vex-voice-ca.key (and vex-voice-ca.srl) OFF the Pi
#    to secure offline storage / password vault, then remove vex-voice-ca.key from the Pi.
#    Runtime Voice Ingress only needs vex-voice.crt and vex-voice.key (0600).
#    rm -f ~/.config/vex/tls/vex-voice-ca.key ~/.config/vex/tls/vex-voice-ca.srl
```

### 4. Configure `~/.config/vex/voice_ingress.json`
```bash
cp ~/V-XN-3.2/vex3/deploy/voice_ingress.example.json ~/.config/vex/voice_ingress.json
chmod 600 ~/.config/vex/voice_ingress.json
nano ~/.config/vex/voice_ingress.json
```
Set:
- `"enabled": true`
- `"bind_host": "<your-pi5-lan-ip>"`
- `"port": 5001`
- `"allowed_ips": ["<your-home-assistant-lan-ip>"]` (wildcard `*`, `0.0.0.0/0`, and `::/0` are rejected!)
- `"token_file": "~/.config/vex/ha_voice_token"`
- `"tls_enabled": true` (never falls back to plaintext HTTP if certs fail)
- `"tls_cert_file": "~/.config/vex/tls/vex-voice.crt"`
- `"tls_key_file": "~/.config/vex/tls/vex-voice.key"`

Verify permissions:
```bash
ls -la ~/.config/vex/ ~/.config/vex/tls/
# Expect: drwx------ ~/.config/vex and ~/.config/vex/tls
#         -rw------- voice_ingress.json, ha_voice_token, vex-voice.key, vex-voice-ca.key
```

### 5. Pi Firewall Restrictions (Preserving SSH & Existing Access)
Restrict port `5001/tcp` strictly to your Home Assistant host IP while **allowing SSH first** so you never lock yourself out, and keeping port `5000` strictly localhost-only (`127.0.0.1:5000`, never exposed via firewall):
```bash
# ALWAYS allow SSH before enabling UFW!
sudo ufw allow OpenSSH

# Allow VEX Voice Ingress (TLS port 5001) ONLY from your Home Assistant host IP
sudo ufw allow from <your-home-assistant-lan-ip> to any port 5001 proto tcp comment 'VEX 3.2 HA Voice Ingress'

# Keep default incoming policy deny (port 5000 stays strictly 127.0.0.1 localhost-only)
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw enable
sudo ufw status verbose
```
*(If using `nftables` directly instead of `ufw`, add an explicit `ip saddr <your-home-assistant-lan-ip> tcp dport 5001 accept` rule in your `input` chain alongside your existing `tcp dport 22 accept` and loopback rules.)*

### 6. TLS Certificate Renewal Procedure
Check remaining certificate lifetime at any time:
```bash
openssl x509 -in ~/.config/vex/tls/vex-voice.crt -noout -enddate
```
To renew `vex-voice.crt` before expiry (zero Home Assistant changes needed while `vex-voice-ca.crt` remains valid — generate the CSR on the Pi, sign it wherever `vex-voice-ca.key` is retained offline, and copy the renewed public `vex-voice.crt` back to `~/.config/vex/tls/vex-voice.crt`):
```bash
# On the Pi: generate a fresh CSR using the existing server key
cd ~/.config/vex/tls
openssl req -new -key vex-voice.key -out vex-voice.csr -subj "/CN=vex.home.arpa"

# On your offline CA host (holding vex-voice-ca.key and vex-voice-ca.crt):
printf 'basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:vex.home.arpa\n' > vex-voice-ext.cnf
openssl x509 -req -in vex-voice.csr \
  -CA vex-voice-ca.crt -CAkey vex-voice-ca.key -CAcreateserial \
  -out vex-voice.crt -days 397 -sha256 -extfile vex-voice-ext.cnf
rm -f vex-voice.csr vex-voice-ext.cnf

# Back on the Pi (after copying renewed public vex-voice.crt into ~/.config/vex/tls/):
chmod 644 ~/.config/vex/tls/vex-voice.crt
openssl verify -CAfile ~/.config/vex/tls/vex-voice-ca.crt ~/.config/vex/tls/vex-voice.crt
sudo systemctl restart vex-console.service
```

---

## Home Assistant `vex_conversation` Integration & Assist Pipeline Setup

### Compatibility Requirements
- **Home Assistant Core:** `2024.12` or newer (tested against the modern `ConversationEntity._async_handle_message` + `async_process` compatibility API, Python `3.12+`/`3.13+`).
- **Required Built-In HA Integrations:** `conversation` and `assist_pipeline` (plus your existing local STT, local TTS, and ESPHome `echo-dot-assist` with custom `Hey Vex` wake word).
- **Zero Impact on Existing Assistants:** Your existing default Assist pipeline, read-only HA monitoring (`vex2/ha_monitor/monitor.py`), and restricted HA vocalizer webhook automation remain completely untouched.

### 1. Copy the Public CA Certificate & Custom Component to Home Assistant
1. Copy **only the public CA certificate** `~/.config/vex/tls/vex-voice-ca.crt` (NEVER copy `.key` files!) to your Home Assistant config directory at:
   `/config/certs/vex-voice-ca.crt`
2. Copy the integration folder `~/V-XN-3.2/vex3/deploy/ha_custom_component/vex_conversation` to:
   `/config/custom_components/vex_conversation`
3. Restart Home Assistant Core so it discovers `vex_conversation`.

### 2. Add & Verify via Home Assistant UI Config Flow
1. In Home Assistant, go to **Settings → Devices & Services → Add Integration** and search for **VEX Astromech Conversation**.
2. Fill in the UI form (stored securely in HA `.storage`, redacted in diagnostic exports, never logged or committed to Git):
   - **VEX Voice Ingress HTTPS URL:** `https://vex.home.arpa:5001` *(HTTP is rejected; certificate verification is always enforced)*
   - **Dedicated VEX Voice Token:** *(paste the token from `~/.config/vex/ha_voice_token`)*
   - **Local CA / Server Certificate Path:** `/config/certs/vex-voice-ca.crt`
   - **Request Timeout:** `4.0` seconds
   - **Satellite Label:** e.g., `Echo Dot` *(display label only)*
3. Submitting tests live verified HTTPS connectivity against `GET /api/voice/health` before creating the entry. (Use **Reconfigure** in the integration menu anytime to rotate the token or update the CA path.)

### 3. Create the Dedicated `"Vex"` Assist Pipeline
1. Go to **Settings → Voice assistants → Add assistant**:
   - **Name:** `Vex`
   - **Conversation agent:** **VEX Astromech** *(zero HA device control; cannot fall back to HA's general control agent)*
   - **Speech-to-text:** Your existing local STT (e.g., Whisper)
   - **Text-to-speech:** Your existing local TTS (e.g., Piper)
   - **Wake word:** Your existing custom **`Hey Vex`** wake word
2. Assign the **`Vex`** pipeline to your rooted Echo Dot Gen 2 satellite (or secondary wake-word slot), leaving all other Home Assistant voice assistants unchanged.

---

## Existing VEX 3.1 Features Preserved

### Secure Echo Dot Vocalizer (Local-Only HA Webhook for Typed Console `SPEAK`)
Your existing VEX 3.1 restricted local-only Home Assistant webhook automation ([`vex3/deploy/ha_vocalizer_automation.example.yaml`](vex3/deploy/ha_vocalizer_automation.example.yaml)) and `~/.config/vex/vocalizer.json` (`chmod 600`) continue powering typed console replies when `SPEAK: ON` is enabled, with `local_only: true`, `mode: single`, `preannounce: false`, and `trace: { stored_traces: 0 }` preventing HA automation trace retention of conversation text or secrets.

### Preserving Read-Only Home Assistant Monitoring
Your read-only HA token remains at `~/.config/vex/ha_token` (`chmod 600`). Keep your existing `vex2/ha_monitor/monitor.py` cron/timer running and point `VEX_HA_STATUS_FILE` / `VEX_HA_MEMORY_FILE` in `vex-console.service` at its snapshots (or use `vex-ha-monitor.service` + `vex-ha-monitor.timer`).

---

## Configuration Reference

| Variable / CLI Flag | Default | Description |
| :--- | :--- | :--- |
| `VEX_HOST` / `--host` | `127.0.0.1` | Flask console bind address (**strictly localhost-only by default**). |
| `VEX_PORT` / `--port` | `5000` | HTTP port for the localhost diagnostics console. |
| `VEX_MODE` / `--mode` | `simulated` (`live` in systemd unit) | Initial telemetry mode (`simulated` or `live`). |
| `VEX_ENABLE_HA` | `true` | Read local HA snapshot (`true`) or report `DISABLED` (`false`). |
| `VEX_HA_STATUS_FILE` | `vex2/ha_monitor/status.json` | Optional read-only path override for side-by-side HA snapshot access. |
| `VEX_HA_MEMORY_FILE` | `vex2/ha_monitor/awareness_state.json` | Optional read-only path override for side-by-side HA awareness state. |
| `VEX_STATE_DIR` / `--state-dir` | `/run/vex` (fallback `/tmp/vex`) | RAM-backed shared state directory. |
| `VEX_VOCALIZER_CONFIG` | `~/.config/vex/vocalizer.json` | Optional path override for external local vocalizer config (typed `SPEAK`). |
| `VEX_ENABLE_SPEECH` | *(uses config)* | Global kill-switch: `false` forces outbound vocalizer `DISABLED`. |
| `VEX_VOICE_INGRESS_CONFIG` | `~/.config/vex/voice_ingress.json` | Optional path override for opt-in VEX 3.2 Voice Ingress config. |
| `VEX_ENABLE_VOICE_INGRESS` | *(uses config; disabled if missing)* | Global kill-switch: `false` forces Voice Ingress `DISABLED`. |
| `VEX_VOICE_TOKEN` | *(reads `token_file`)* | Optional env override for dedicated voice ingress token (prefer `chmod 600` file). |
| `VEX_COMMAND_TOKEN` | *(unset)* | Optional shared token (or `~/.config/vex/command_token` mode `0600`) for localhost/remote console commands. |

---

## Optional: 1920×1080 Chromium Kiosk Setup (HP E223 Primary Monitor)

```bash
chmod +x ~/V-XN-3.2/vex3/deploy/start-kiosk-1080p.sh
~/V-XN-3.2/vex3/deploy/start-kiosk-1080p.sh
```
Update `~/.config/labwc/autostart` (Wayland) or `~/.config/autostart/vex-kiosk-1080p.desktop` (X11) to point at `/home/<your-user>/V-XN-3.2/vex3/deploy/start-kiosk-1080p.sh`.

---

## Real-Hardware Acceptance Test Checklist (Raspberry Pi 5 + Echo Dot)

Run these checks on the physical Pi 5 and Home Assistant instance after cutover:

### 1. Services, Localhost Isolation, TLS & Firewall
```bash
systemctl status vex-core.service vex-console.service --no-pager
ss -tlnp | grep -E '5000|5001'                       # Expect 127.0.0.1:5000 and <pi-lan-ip>:5001 only
sudo ufw status verbose                              # Confirm SSH + HA-only 5001; port 5000 NOT open
curl -sS http://127.0.0.1:5000/api/health            # Expect version "3.2", voice_ingress_state "LISTENING"
curl -sS --cacert ~/.config/vex/tls/vex-voice-ca.crt \
  -H "Authorization: Bearer $(cat ~/.config/vex/ha_voice_token)" \
  https://vex.home.arpa:5001/api/voice/health        # Expect {"status":"ok",...,"tls":true}
```
- [ ] Verify a connection attempt to `https://vex.home.arpa:5001` from any non-HA LAN host is dropped by the firewall (or returns `403 FORBIDDEN` if allowed through firewall).
- [ ] Verify the HP E223 console header shows `VOICE: TLS` and `SPEECH: READY` with zero browser console errors.

### 2. Wake-Word & Speech Recognition (`"Hey Vex"`)
- [ ] Say `"Hey Vex, how are your temps?"` near the Echo Dot — confirm wake word triggers the dedicated `Vex` pipeline, STT transcribes accurately, and the HP E223 **CONVERSATION** panel displays a green-accented `YOU · VOICE` turn with live Pi 5 temperature + cooler RPM and `VOICE PIPELINE` badge.
- [ ] Confirm conversational replies remain separate from `SYSTEM EVENT LOG`.
- [ ] Confirm existing other Home Assistant voice assistants still function normally, and saying a device-control phrase to `"Hey Vex"` (e.g., `"Hey Vex, turn off all lights"`) does **not** control any HA device.

### 3. Native 480×320 SPI Faceplate Synchronization & Daytime Nap Wake
- [ ] Confirm `/dev/fb1` displays the spoken reply, chirp, and iris expression cleanly (and paginates multi-page replies smoothly) without interrupting the 8 FPS loop or physical touch/bolt/PIR priority.
- [ ] Wait for a daytime nap (`SLEEPING`), then ask `"Hey Vex, are you awake?"` — confirm Vex wakes cleanly on `/dev/fb1` and answers aloud.

### 4. Single Audio Playback & Preserved Typed `SPEAK`
- [ ] Confirm each spoken `"Hey Vex"` question produces **exactly one** Echo Dot spoken response (via Assist TTS, zero duplicate vocalizer webhook announcement).
- [ ] Type a question in the HP E223 console with `SPEAK: ON` — confirm a red-accented `YOU · TYPED` turn appears in the same shared transcript and speaks once via the restricted vocalizer webhook (`HA ACCEPTED`). Toggle `SPEAK: OFF` and verify typed silence (`MUTED`).

### 5. Legitimate Follow-Up Questions
- [ ] Immediately after Vex finishes answering a spoken question, ask short follow-ups (`"Hey Vex, what about RAM?"`, `"Hey Vex, how is CPU?"`, `"Hey Vex, thanks"`) — confirm every legitimate follow-up is answered normally and never falsely suppressed.

### 6. Acoustic Echo Suppression
- [ ] Confirm Vex's spoken playback never self-triggers `"Hey Vex"` or enters a self-talk loop; if Echo Dot acoustics feed back Vex's own multi-word reply within the 8-second echo window, confirm it is cleanly suppressed (`ECHO_SUPPRESSED`) without speaking back.

### 7. Overnight Silence (`00:00–07:00 America/New_York`)
- [ ] *(Physical Echo Dot validation — extends automated `IntentResponse` contract tests)* During overnight standby, say `"Hey Vex, how is CPU?"`:
  - Confirm the turn appears silently in the HP E223 web console (`VOICE: NIGHT`, `FP: NIGHT DARK`, `NIGHT MUTE`).
  - Confirm `/dev/fb1` stays completely dark.
  - Confirm the Echo Dot stays completely silent with **no unwanted fallback announcement** and nothing replays at `07:00`.

### 8. Simulation Mode Isolation
- [ ] Switch the console to **SIM** and ask `"Hey Vex, status?"` — confirm `VOICE: SIM`, honest simulation-mode text recorded in the console (`FP: SIM`, `SIM MUTED`), physical Echo Dot speech suppressed, and `/dev/fb1` + `/run/vex/state.json` completely untouched. Switch back to **LIVE**.

### 9. Service Restart Persistence & Bounded RAM
- [ ] Run `sudo systemctl restart vex-core.service` and separately `sudo systemctl restart vex-console.service` — confirm `/run/vex` permissions (`0750`) persist across independent restarts, `VOICE: TLS` and `CORE: LIVE` recover automatically, and zero conversation databases or transcript files are written to disk (`find ~/V-XN-3.2 -name '*.db' -o -name '*.sqlite*'`).

---

## Monitoring Commands (CPU, Memory, Cooling, Throttling & Logs)

```bash
# Live CPU & RSS memory for Vex Core, Diagnostics Console, and Chromium
ps -eo pid,ppid,cmd,%cpu,%mem,rss --sort=-%cpu | grep -E 'vex2\.py|vex3/app\.py|chromium|PID'

# System-wide memory & load
free -h && uptime

# Pi 5 core temperature, CPU clock, and undervoltage/throttling bitmask (0x0 = healthy)
vcgencmd measure_temp && vcgencmd measure_clock arm && vcgencmd get_throttled

# Active Cooler fan RPM & PWM cooling state
cat /sys/class/hwmon/hwmon*/fan*_input 2>/dev/null || echo "No fan RPM sensor"

# Follow live service logs (verify zero tokens, secrets, or transcripts logged)
journalctl -u vex-core.service -u vex-console.service -f
```

---

## Rollback Procedures

### Roll Back from VEX 3.2 to Production VEX 3.1 (Under 60 Seconds)
Because `~/V-XN-3.1` was never modified, rollback restores VEX 3.1 cleanly:

```bash
# 1. Stop VEX 3.2 services (never run two core instances simultaneously)
sudo systemctl stop vex-console.service vex-core.service

# 2. Restore backed-up VEX 3.1 systemd units
sudo cp ~/.config/vex/backup-vex31/vex-core.service /etc/systemd/system/vex-core.service
sudo cp ~/.config/vex/backup-vex31/vex-console.service /etc/systemd/system/vex-console.service

# 3. Reload systemd and restart production VEX 3.1
sudo systemctl daemon-reload
sudo systemctl enable --now vex-core.service vex-console.service
curl -sS http://127.0.0.1:5000/api/health
```
- **Home Assistant Rollback:** In **Settings → Voice assistants**, reassign your Echo Dot satellite back to its prior Assist pipeline, and optionally disable or delete the **VEX Astromech Conversation** integration under **Settings → Devices & Services** (your existing HA vocalizer automation and read-only monitoring remain completely unaffected).
- *(Optional Pi cleanup: close port `5001` in `ufw` via `sudo ufw status numbered` / `sudo ufw delete <num>` while leaving `OpenSSH` intact.)*

### Roll Back from VEX 3.1 to Production VEX 3.0
```bash
sudo systemctl stop vex-console.service vex-core.service
sudo cp ~/.config/vex/backup-vex30/vex-core.service /etc/systemd/system/vex-core.service
sudo cp ~/.config/vex/backup-vex30/vex-console.service /etc/systemd/system/vex-console.service
sudo systemctl daemon-reload
sudo systemctl enable --now vex-core.service vex-console.service
```

---

## Project Layout

```text
V-XN/
├── data/
│   ├── messages.json                                  # Preserved v1 personality data
│   └── messages_m0_4.json                             # Preserved Vex 2.0/3.x personality & chirps (read-only)
├── vex2/
│   ├── vex2.py                                        # Native 480x320 SPI faceplate, touch, serial motion & display_reply sync
│   ├── vex2_display_astromech_approved.py             # Preserved RGB565 /dev/fb1 framebuffer driver
│   ├── ha_awareness.py                                # Preserved read-only HA interpreter & privacy exclusions
│   └── ha_monitor/monitor.py                          # Preserved read-only HA snapshot collector
├── vex3/
│   ├── app.py                                         # Localhost-only Flask console + opt-in VoiceIngressServer lifecycle
│   ├── auth.py                                        # Browser-origin CSRF + loopback/token command guard
│   ├── conversation.py                                # Shared local RAM-only conversation engine, echo guard & policies
│   ├── engine.py                                      # Dual-mode LIVE/SIM diagnostics, conversation & voice orchestrator
│   ├── ha_reader.py                                   # 4-state read-only HA snapshot reader (VEX_ENABLE_HA)
│   ├── hardware.py                                    # Read-only Pi 5 / Debian 13 hardware & sensor collector
│   ├── personality_bridge.py                          # Read-only bridge over messages_m0_4.json + chirps
│   ├── state_bus.py                                   # Atomic tmpfs state bus, replay-protected command queue & acks
│   ├── vocalizer.py                                   # Independent restricted async speech adapter (ha_webhook preferred)
│   ├── voice_ingress.py                               # Opt-in verified-TLS, IP-allowlisted narrow voice ingress listener
│   ├── requirements.txt                               # Isolated Flask runtime dependency for vex-console.service
│   ├── templates/ & static/                           # Dark sci-fi HUD (1920x1080, mobile & 480x320)
│   └── deploy/                                        # systemd units, tmpfiles.d, kiosk launcher, HA vocalizer & vex_conversation
├── requirements-test.txt                              # Complete test dependency set (Flask, Pillow, pyserial) for isolated venv testing
└── tests/                                             # Complete VEX 3.0 + Patch 01 + VEX 3.1 + VEX 3.2 test suite
```

This is the Way.
