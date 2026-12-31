# V-XN // Vex 3.3

> A tiny astromech companion for Raspberry Pi.

V-XN is a Star Wars–inspired astromech companion for Raspberry Pi. It quietly monitors Home Assistant, tracks system health, reacts to touch and motion, spars playfully with the operator, judges questionable engineering choices, and occasionally reminds everyone that it's probably DNS.

**Vex 3.3 (Phase 6B — Local Conversational Intelligence)** builds on **Vex 3.2 (Phase 6A — Hey Vex Voice Input Integration)** and **Vex 3.1** (`vex2/vex2.py` + `vex3/`) for a **Raspberry Pi 5 (4GB RAM, Debian 13)** driving an **HP E223 1920×1080** primary monitor, a native **480×320 SPI faceplate**, and a rooted **Echo Dot Gen 2** (`echo-dot-assist` / ESPHome), adding:
- **Optional Local Ollama Provider (`vex3/llm_provider.py`):** Disabled by default. Enhances open-ended conversational questions over the existing persistent SSH loopback tunnel (`http://127.0.0.1:11435`) while **VEX remains the deterministic authority** for all telemetry, privacy boundaries, safety policies, and fallback replies.
- **Deterministic Interaction Profiles & Out-of-Model Safety Policies (`vex3/personality_profiles.py`):** Five deterministic profiles (`UNKNOWN` default, `FAMILY`, `JUNIOR_CREW`, `GUEST`, and temporary owner-authenticated `BOSS`) with defense-in-depth post-generation policy checks, distress-aware sarcasm override, and extended child-safe privacy/secrecy protections on default shared voice.
- **Authenticated Localhost-Only Boss Mode Lease (`vex3/auth.py`, `vex3/app.py`):** Requires a dedicated owner credential (`~/.config/vex/owner_token`, separate from all other tokens), CSRF protection, failed-attempt rate limiting, and a temporary RAM-only lease (`15m` default, `60m` max) with visible countdown and one-click `REVERT` to `UNKNOWN`. Shared voice satellites always remain family-safe.
- **Bounded RAM-Only Console Conversation Memory (`vex3/conversation_memory.py`):** Optional short-term follow-up context (max 4 turns, 5-minute inactivity TTL, `2048`-token context budget enforcement) isolated by `(session_id, profile)` and cleared immediately on profile change, Boss lease expiry/revocation, or restart. Shared Assist voice remains stateless.
- **Diagnostics Console AI & Profile Status HUD:** Compact inline status pills (`LLM`, `PROFILE`, `VOICE`, `SPEECH`), safe diagnostic metrics (`MDL`, `LAT`, `OK`, `FB`, `BLK`, `MEM`), and per-turn `VOICE`/`TYPED` + `DETERMINISTIC`/`LOCAL AI`/`FALLBACK` badges across 1920×1080, 390×844, and 480×320 with zero extra polling.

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
│ • ADS7846 touch (/dev/input/...)   │    │ • Shared ConversationEngine (Deterministic First!)  │
│ • ESP32 PIR (/dev/serial/by-id/..) │    │   ├── Telemetry / Privacy / Lore ──▶ Local Engine   │
│ • Daytime naps & 00:00–07:00 ET    │    │   └── Eligible Open-Ended ──▶ Optional Ollama LLM   │
│ • display_reply pagination & eyes  │    │       • http://127.0.0.1:11435 (/api/generate only) │
└────────────────┬───────────────────┘    │       • Out-of-model safety filter + clean fallback │
                 │ atomic tmpfs (~1s)     │ • ProfileManager (UNKNOWN default; auth BOSS lease) │
                 ▼                        │ • RAM-only ConversationMemory (console sessions)    │
          /run/vex/state.json (0750) ◀── /run/vex/commands/   │                        │
                                                              ▼                        ▼
                                                   HA Assist TTS (voice)    HA Vocalizer Webhook
                                                   (single playback)        (typed SPEAK only)
                                                                                       ▲
                                                    vex-ollama-tunnel.service ─────────┘ (optional)
                                                    127.0.0.1:11435 ──SSH──▶ Ubuntu CUDA Ollama
```

### Key Guarantees
- **VEX Remains the Authority:** Deterministic Raspberry Pi telemetry, read-only Home Assistant awareness, privacy boundaries, overnight standby, simulation isolation, restraining-bolt authority, and safety rules always take precedence. The local LLM is an untrusted, optional text-generation resource only — zero shell access, file writes, HA device control, actuator control, tool calling, or policy overrides.
- **Single-Core Hardware Ownership:** Only one `vex-core.service` instance may ever run at a time, and only `vex-core.service` accesses `/dev/fb1`, ADS7846 touch, and ESP32 CP2102 serial. `vex-console.service` stays isolated (`video` group only) and performs all network I/O outside the 8 FPS animation loop.
- **Localhost-Only Diagnostics Console & Session-Scoped Boss Lease:** Flask always binds to `127.0.0.1:5000`. The opt-in Voice Ingress listener is **disabled by default**, never exposes the HUD, telemetry, commands, or configuration, requires verified TLS (`tls_enabled: true`, never downgrading to HTTP), enforces an explicit HA source-IP allowlist, and uses a dedicated voice token separate from `ha_token`, `ha_vocalizer_secret`, `command_token`, and `owner_token`.
- **Zero microSD Wear & Bounded RAM:** Shared state (`/run/vex/`) lives on RAM-backed `tmpfs` (`0750`, `UMask=0027`, `RuntimeDirectoryPreserve=yes`; `PrivateTmp=true` isolates only `/tmp` and `/var/tmp`). Visible transcript (**10 turns**), short-term AI memory (**4 turns**, 5-min TTL), System Event Log (**100 events**), and auth/vocalizer counters are strictly RAM-only with zero persistent conversation databases or logs written to disk.
- **Strict Overnight Silence (`00:00–07:00 America/New_York`) & Simulation Isolation:** During overnight standby or simulation mode, both typed and spoken questions are recorded honestly in the web console while keeping `/dev/fb1` dark (or untouched in SIM), suppressing physical speech playback (`suppress_speech: true`, empty speech payload), never invoking the LLM, and never queuing overnight replies for morning playback.
- **Read-Only HA Monitoring & Privacy Exclusions:** Existing read-only Home Assistant monitoring (`vex2/ha_monitor/monitor.py`, `vex2/ha_awareness.py`, `vex3/ha_reader.py`) and privacy exclusions (bedrooms, cameras, smoke, CO, safety nodes) remain completely intact. `vex_conversation` declares `ConversationEntityFeature(0)` (zero HA device control) and never falls back to HA's general-purpose control agent.

---

## Side-by-Side Installation (Preserving Production VEX 3.2)

Do **not** overwrite your working production **VEX 3.2** (`~/V-XN-3.2`), **VEX 3.1** (`~/V-XN-3.1`), or **VEX 3.0** (`~/V-XN-3.0`) directories. Deploy VEX 3.3 side-by-side in `~/V-XN-3.3` for clean verification and instant rollback:

1. **Leave `~/V-XN-3.2` untouched** and back up your active VEX 3.2 systemd units (and any drop-in overrides):
   ```bash
   mkdir -p ~/.config/vex/backup-vex32
   sudo cp /etc/systemd/system/vex-core.service ~/.config/vex/backup-vex32/
   sudo cp /etc/systemd/system/vex-console.service ~/.config/vex/backup-vex32/
   # If you use systemd drop-in overrides, back them up too:
   sudo cp -a /etc/systemd/system/vex-core.service.d ~/.config/vex/backup-vex32/ 2>/dev/null || true
   sudo cp -a /etc/systemd/system/vex-console.service.d ~/.config/vex/backup-vex32/ 2>/dev/null || true
   ```
2. **Clone `vex-3.3` into a separate directory (`~/V-XN-3.3`):**
   ```bash
   git clone -b vex-3.3 https://github.com/jorakvoss/V-XN.git ~/V-XN-3.3
   cd ~/V-XN-3.3
   ```
3. **Create an isolated virtual environment for the VEX 3.3 console:**
   ```bash
   python3 -m venv vex3/.venv
   vex3/.venv/bin/pip install --upgrade pip
   vex3/.venv/bin/pip install -r vex3/requirements.txt
   ```
4. **Run the complete regression suite locally before touching production services:**
   - **Using system Python (recommended on Pi 5 with `python3-pil`, `python3-serial`, and `fonts-dejavu-core` installed via `apt`):**
     ```bash
     cd ~/V-XN-3.3
     python3 -m unittest discover -s tests -v
     ```
   - **Or running inside `vex3/.venv` (isolated venv without `--system-site-packages`):** install [`requirements-test.txt`](requirements-test.txt) (adds `Pillow` and `pyserial` alongside `Flask`):
     ```bash
     cd ~/V-XN-3.3
     vex3/.venv/bin/pip install -r requirements-test.txt
     vex3/.venv/bin/python -m unittest discover -s tests -v
     ```
5. **Optional non-disruptive stage preview (while VEX 3.2 stays live):**
   ```bash
   ~/V-XN-3.3/vex3/.venv/bin/python ~/V-XN-3.3/vex3/app.py --host 127.0.0.1 --port 5050 --mode simulated
   ```
   Open `http://127.0.0.1:5050/` to inspect the VEX 3.3 console (`LLM: OFF`, `UNKNOWN` default while unconfigured), then press `Ctrl+C`.
6. **Configure optional local LLM (`~/.config/vex/llm.json`) and dedicated owner credential (`~/.config/vex/owner_token`)** (see sections below — both remain optional; VEX 3.3 runs cleanly with LLM disabled and Boss Mode locked).
7. **Single-core cutover (NEVER run two `vex-core` instances simultaneously):**
   ```bash
   sudo systemctl stop vex-console.service vex-core.service
   pgrep -af 'vex2\.py|vex3/app\.py' || echo "Clean — no active VEX processes"

   sudo cp ~/V-XN-3.3/vex3/deploy/vex-core.service /etc/systemd/system/vex-core.service
   sudo cp ~/V-XN-3.3/vex3/deploy/vex-console.service /etc/systemd/system/vex-console.service
   sudo nano /etc/systemd/system/vex-core.service      # verify User=, Group=, paths
   sudo nano /etc/systemd/system/vex-console.service   # preserve VEX_HA_STATUS_FILE / VEX_HA_MEMORY_FILE if set

   sudo systemctl daemon-reload
   sudo systemctl enable --now vex-core.service
   sudo systemctl enable --now vex-console.service
   ```
   *(All existing `~/.config/vex/` files — `ha_token`, `vocalizer.json`, `voice_ingress.json`, `ha_voice_token`, and `tls/vex-voice.*` — are preserved in place and reused automatically by VEX 3.3.)*

*(First-time Raspberry Pi 5 installations also install system packages and `/etc/tmpfiles.d/vex.conf`:)*
```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-pil python3-serial python3-requests fonts-dejavu-core curl openssl ufw
sudo apt install -y raspi-utils   # Optional: live undervoltage/throttling via vcgencmd
sudo apt install -y chromium      # Optional: HP E223 1920x1080 kiosk mode

sudo cp ~/V-XN-3.3/vex3/deploy/vex-tmpfiles.conf /etc/tmpfiles.d/vex.conf
sudo nano /etc/tmpfiles.d/vex.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/vex.conf
ls -ld /run/vex   # Expect: drwxr-x--- ... <user> <group> /run/vex
```

---

## Existing Verified Local Ollama Infrastructure (Phase 6B)

VEX 3.3 uses the already-provisioned local LLM infrastructure without modifying the remote server, SSH configuration, or firewall:

- **Remote Inference Host:** Separate Ubuntu server running Ollama with NVIDIA CUDA acceleration, bound strictly to `localhost` on the server, with cloud inference features explicitly disabled.
- **Restricted SSH Forwarding Tunnel:** Persistent `vex-ollama-tunnel.service` on the Raspberry Pi authenticating with a dedicated SSH key to a forwarding-only account (no authorized shell execution or SFTP access).
- **Local Loopback Endpoint:** `http://127.0.0.1:11435` (always prefer literal `127.0.0.1` over `localhost` to avoid blocking libc DNS lookups inside request deadlines).
- **Security Boundary Clarification:** SSH restricts the **forwarding destination** (the Ollama API port on the server's loopback), not individual HTTP routes. VEX enforces **application-layer API restrictions** — strictly calling only `POST /api/generate`, enforcing the local model allowlist, disabling cloud models and model downloads, blocking HTTP redirects, ignoring proxy environment variables, and capping prompt/response/concurrency budgets.

### Read-Only Tunnel & Ollama Verification Commands
Run these on the Raspberry Pi (read-only checks; does not modify the tunnel or server):
```bash
# 1. Verify persistent SSH tunnel service and local loopback listener
systemctl status vex-ollama-tunnel.service --no-pager
ss -tln | grep 11435

# 2. Verify Ollama version and installed local models over the loopback tunnel
curl -fsS --max-time 3 http://127.0.0.1:11435/api/version && echo
curl -fsS --max-time 3 http://127.0.0.1:11435/api/tags | python3 -m json.tool

# 3. Inspect loaded models / GPU allocation (when warm)
curl -fsS --max-time 3 http://127.0.0.1:11435/api/ps | python3 -m json.tool
```
On the Ubuntu server (read-only GPU/memory check):
```bash
nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv
```

---

## Local Configuration & Credentials (VEX 3.3)

All local configuration files and credentials live strictly outside Git under `~/.config/vex/` with `0700` directory permissions and `0600` file permissions. Never commit real credentials, keys, certificates, entity IDs, or private LAN IP addresses.

### 1. Optional Local LLM Configuration (`~/.config/vex/llm.json`)
The LLM provider is **disabled by default** (`"enabled": false`) until you create and enable `~/.config/vex/llm.json`:
```bash
mkdir -p ~/.config/vex
chmod 700 ~/.config/vex
cp ~/V-XN-3.3/vex3/deploy/llm.example.json ~/.config/vex/llm.json
chmod 600 ~/.config/vex/llm.json
nano ~/.config/vex/llm.json
```
Key fields in `~/.config/vex/llm.json`:
- `"enabled": true` *(keep `false` or set `VEX_ENABLE_LLM=false` to disable immediately)*
- `"endpoint": "http://127.0.0.1:11435"` *(literal loopback recommended; non-loopback endpoints are rejected)*
- `"model"`: choose between the two approved local models:
  - **`"qwen3:4b-instruct"` (Recommended):** Superior conversational personality (~85% GPU allocation at `num_ctx: 2048`, ~15–19 tok/s, ~2.0–4.5s warm responses).
  - **`"qwen3:1.7b"` (Lower-Latency Alternative):** Faster voice turnaround (~100% GPU allocation, ~55 tok/s, ~2.0s warm responses) — fits comfortably inside the default `3.2s` LLM deadline.
- `"num_ctx": 2048`, `"num_predict": 96`, `"keep_alive": "10m"`, `"max_concurrent": 1`
- `"timeout_seconds": 3.2` *(production default; see Coordinated Timeout Configuration below if opting into `5.5s` for `qwen3:4b-instruct`)*

### 2. Dedicated Owner Credential for Temporary Boss Mode (`~/.config/vex/owner_token`)
Boss Mode requires a **dedicated owner credential** completely separate from `ha_token`, `ha_vocalizer_secret`, `ha_voice_token`, and `command_token`. Localhost access alone never authorizes Boss Mode; if `~/.config/vex/owner_token` is absent, Boss Mode activation fails closed (`503`).
```bash
OWNER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s\n' "$OWNER_TOKEN" > ~/.config/vex/owner_token
chmod 600 ~/.config/vex/owner_token
echo "Store this dedicated VEX owner credential in your password manager (never commit to Git):"
echo "  $OWNER_TOKEN"
```

### 3. Boss Mode Browser Session Behavior & Safe Revocation
- **Separate Browser Profiles & Independent Cookie Jars:** The temporary Boss Mode lease (`15m` default, `60m` max, RAM-only) is bound to an `HttpOnly; SameSite=Strict` cookie (`vex_boss_session`). A separate browser profile, incognito window, or different browser has an independent cookie jar and **never** inherits Boss Mode, never views the Boss countdown, and never accesses Boss Mode transcripts or memory.
- **Multiple Tabs Sharing the Same Browser Profile:** Standard browsers share cookies across tabs within the **same browser profile / cookie jar**. VEX does **not** implement per-tab identity inside a shared cookie jar; all tabs open in the same browser profile share that authenticated Boss lease while it is active.
- **Safely Leaving the Console:** Before stepping away from the HP E223 monitor or a shared browser profile, click the one-click **`REVERT`** button in the Conversation panel. This immediately revokes the lease server-side, clears `vex_boss_session` across all tabs in that profile, wipes Boss RAM memory, and reverts to `UNKNOWN`. Service restarts also unconditionally revert to `UNKNOWN` with empty memory.
- **Shared Voice Satellites:** Always remain strictly family-safe (`UNKNOWN` / non-`BOSS`) and stateless, even while a local console Boss lease is active.

---

## Coordinated Timeout Configuration (Defaults vs. Optional 4B Preset)

VEX 3.3 **preserves all existing production timeout defaults unchanged**:

| Layer | Production Default (Unchanged) | Optional Coordinated 4B Preset | Timeout Scope |
| :--- | :--- | :--- | :--- |
| **LLM Provider (`~/.config/vex/llm.json`)** | **`3.2s`** | **`5.5s`** | **Overall monotonic request deadline** across TCP connect, request send, slow response headers, and slow response body (`_DeadlineSocket`, literal `127.0.0.1`). |
| **Voice Ingress (`~/.config/vex/voice_ingress.json`)** | **`5.0s`** | **`6.5s`** | **Transport per-socket I/O timeout** on port 5001 (`socket_timeout_seconds`). Leaves `1.0s` margin above `5.5s` LLM deadline for routing, policy checks, fallback, and up to `0.25s` SPI faceplate ack. |
| **HA `vex_conversation` Client (HA Config Entry)** | **`4.0s`** | **`7.5s`** | **Client HTTP socket timeout** (`MAX_TIMEOUT_SECONDS = 10.0`, step `0.5`). Leaves `1.0s` margin above `6.5s` (`2.0s` above `5.5s`) for TLS handshake, LAN transit, fallback, and faceplate sync. |

### Important: How to Apply the Optional 4B Preset to an Existing Home Assistant Setup
Updating `vex_conversation` files or changing defaults in code does **NOT** automatically modify an existing configured Home Assistant entry stored in HA's `.storage/core.config_entries`. If you opt into the coordinated 4B preset, update all three layers together:
1. In `~/.config/vex/llm.json`, set `"timeout_seconds": 5.5`.
2. In `~/.config/vex/voice_ingress.json`, set `"socket_timeout_seconds": 6.5`, then restart `vex-console.service`.
3. In Home Assistant UI, open **Settings → Devices & Services → VEX Astromech Conversation**, click the three-dot menu (**⋮**) → **Reconfigure**, change **Request Timeout** from `4.0` to **`7.5`** (leave the voice token blank to preserve your existing token), and submit so Home Assistant reloads the config entry cleanly.

*(With the unchanged `3.2s / 4.0s / 5.0s` defaults, warm `qwen3:1.7b` replies succeed comfortably, while slower `qwen3:4b-instruct` turns exceeding `3.2s` or cold loads fall back cleanly to deterministic replies without timing out Home Assistant Assist.)*

---

## Verified HTTPS Voice Ingress Setup (`vex.home.arpa`)

All voice ingress credentials, certificates, private keys, and configuration files live strictly outside Git under `~/.config/vex/`. *(If upgrading from VEX 3.2, your existing DNS record, token, TLS certs, `voice_ingress.json`, and UFW rules remain completely valid — skip straight to verifying them.)*

### 1. Internal DNS (`vex.home.arpa`)
Create a local DNS A-record in Pi-hole (or your LAN router) resolving **`vex.home.arpa`** (RFC 8375 internal home domain) to your Raspberry Pi 5's static LAN IP address. Verify from your Home Assistant host that `vex.home.arpa` resolves cleanly to the Pi 5.

### 2. Generate Dedicated Voice Ingress Token (Separate from All Other Credentials)
Never reuse `ha_token`, `ha_vocalizer_secret`, `command_token`, or `owner_token`:
```bash
mkdir -p ~/.config/vex
chmod 700 ~/.config/vex

VOICE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s\n' "$VOICE_TOKEN" > ~/.config/vex/ha_voice_token
chmod 600 ~/.config/vex/ha_voice_token
```

### 3. Generate Local Root CA & Leaf TLS Certificate (`SAN: DNS:vex.home.arpa`)
Issuing a local CA once and signing a renewable leaf certificate with `subjectAltName = DNS:vex.home.arpa` lets Home Assistant verify the server certificate cleanly via `ca_cert_path` and lets you renew the leaf certificate later without reconfiguring Home Assistant:

```bash
mkdir -p ~/.config/vex/tls
chmod 700 ~/.config/vex/tls
cd ~/.config/vex/tls

openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -nodes -days 3650 \
  -keyout vex-voice-ca.key \
  -out vex-voice-ca.crt \
  -subj "/CN=VEX Local Voice CA" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"

openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -nodes \
  -keyout vex-voice.key \
  -out vex-voice.csr \
  -subj "/CN=vex.home.arpa"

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

rm -f vex-voice.csr vex-voice-ext.cnf
chmod 600 vex-voice-ca.key vex-voice.key
chmod 644 vex-voice-ca.crt vex-voice.crt
openssl verify -CAfile vex-voice-ca.crt vex-voice.crt
# Recommended PKI hardening: move vex-voice-ca.key off the Pi to secure offline storage.
```

### 4. Configure `~/.config/vex/voice_ingress.json` & Firewall
```bash
cp ~/V-XN-3.3/vex3/deploy/voice_ingress.example.json ~/.config/vex/voice_ingress.json
chmod 600 ~/.config/vex/voice_ingress.json
nano ~/.config/vex/voice_ingress.json
```
Firewall (always allow SSH before enabling UFW; never expose port `5000`):
```bash
sudo ufw allow OpenSSH
sudo ufw allow from <your-home-assistant-lan-ip> to any port 5001 proto tcp comment 'VEX HA Voice Ingress'
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw enable
sudo ufw status verbose
```

### 5. TLS Certificate Renewal Procedure
Check remaining certificate lifetime (`openssl x509 -in ~/.config/vex/tls/vex-voice.crt -noout -enddate`). To renew before expiry without reconfiguring Home Assistant, generate a fresh CSR on the Pi (`openssl req -new -key vex-voice.key -out vex-voice.csr -subj "/CN=vex.home.arpa"`), sign it on your offline CA host with `subjectAltName=DNS:vex.home.arpa`, copy the renewed public `vex-voice.crt` back to `~/.config/vex/tls/vex-voice.crt` (`chmod 644`), verify with `openssl verify -CAfile vex-voice-ca.crt vex-voice.crt`, and restart `vex-console.service`.

---

## Home Assistant `vex_conversation` Integration & Assist Pipeline Setup

### Compatibility Requirements
- **Home Assistant Core:** `2024.12` or newer (Python `3.12+`/`3.13+`), `conversation` and `assist_pipeline` built-in integrations, plus your existing local STT, local TTS, and ESPHome `echo-dot-assist` (`Hey Vex` wake word).
- **Zero Impact on Existing Assistants:** Your existing default Assist pipeline, read-only HA monitoring (`vex2/ha_monitor/monitor.py`), and restricted HA vocalizer webhook automation (`vex3/deploy/ha_vocalizer_automation.example.yaml`, `local_only: true`, `mode: single`, `preannounce: false`, `trace: { stored_traces: 0 }`) remain completely untouched.
- **Upgrading from VEX 3.2:** Your existing `/config/custom_components/vex_conversation` and `/config/certs/vex-voice-ca.crt` continue working without modification. Updating to `manifest.json` version `3.3.0` is optional; use **Reconfigure** in HA UI only if opting into the `7.5s` coordinated 4B timeout preset.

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
| `VEX_VOCALIZER_CONFIG` | `~/.config/vex/vocalizer.json` | Optional path override for external local vocalizer config (`ha_webhook` preferred). |
| `VEX_ENABLE_SPEECH` | *(uses config)* | Global kill-switch: `false` forces outbound vocalizer `DISABLED`. |
| `VEX_VOICE_INGRESS_CONFIG` | `~/.config/vex/voice_ingress.json` | Optional path override for opt-in Voice Ingress config. |
| `VEX_ENABLE_VOICE_INGRESS` | *(uses config; disabled if missing)* | Global kill-switch: `false` forces Voice Ingress `DISABLED`. |
| `VEX_VOICE_TOKEN` | *(reads `token_file`)* | Optional env override for dedicated voice ingress token (prefer `chmod 600` file). |
| `VEX_LLM_CONFIG` | `~/.config/vex/llm.json` | Optional path override for local Ollama provider config (disabled by default). |
| `VEX_ENABLE_LLM` | *(uses config; disabled if missing)* | Global kill-switch: `false` forces local LLM `OFF`. |
| `VEX_OWNER_TOKEN_FILE` | `~/.config/vex/owner_token` | Dedicated owner credential file (`chmod 600`) for localhost Boss Mode leases. |
| `VEX_OWNER_TOKEN` | *(reads `VEX_OWNER_TOKEN_FILE`)* | Optional env override for dedicated owner credential (separate from `VEX_COMMAND_TOKEN`). |
| `VEX_COMMAND_TOKEN` | *(unset)* | Optional shared token (or `~/.config/vex/command_token` mode `0600`) for general console commands. |

---

## Optional: 1920×1080 Chromium Kiosk Setup (HP E223 Primary Monitor)

```bash
chmod +x ~/V-XN-3.3/vex3/deploy/start-kiosk-1080p.sh
~/V-XN-3.3/vex3/deploy/start-kiosk-1080p.sh
```
Update `~/.config/labwc/autostart` (Wayland) or `~/.config/autostart/vex-kiosk-1080p.desktop` (X11) to point at `/home/<your-user>/V-XN-3.3/vex3/deploy/start-kiosk-1080p.sh`.

---

## Real-Hardware Acceptance Test Checklist (VEX 3.3)

> **Validation Boundary Note:** Automated offline tests (115+ unit/integration tests using loopback mocks) verify deterministic routing, policy enforcement, deadlines, auth/CSRF, session isolation, and fallback logic. The **physical acceptance checks below have NOT yet been executed on live hardware** and must be run on the Raspberry Pi 5, Echo Dot, Home Assistant, and Ubuntu GPU server after side-by-side deployment.

### A. Service & Infrastructure Verification
- [ ] Verify `vex-core.service` and `vex-console.service` are active and only one `vex-core` process exists (`pgrep -af 'vex2\.py'`).
- [ ] Verify `curl -sS http://127.0.0.1:5000/api/health` returns `"version": "3.3"`, `"core_status": "ONLINE"`, `"voice_ingress_state": "LISTENING"`, and expected `"llm_state"`.
- [ ] Verify existing read-only HA monitor (`status.json` fresh) and `ss -tlnp | grep -E '5000|5001|11435'` shows `127.0.0.1:5000`, `<pi-lan-ip>:5001`, and `127.0.0.1:11435`.
- [ ] Verify `vex-ollama-tunnel.service` is active, `curl -fsS http://127.0.0.1:11435/api/tags` lists `qwen3:4b-instruct` and `qwen3:1.7b`, and `nvidia-smi` on the Ubuntu server confirms healthy GPU availability.
- [ ] Test tunnel resilience: briefly interrupt/restart `vex-ollama-tunnel.service` (and verify after Pi reboot) that the tunnel reconnects automatically and VEX recovers to `LLM: READY`.

### B. Deterministic Telemetry Precedence
- [ ] Ask typed and spoken questions for Pi-hole/network status (`"How is Pi-hole doing?"`), CPU/RAM/temperature (`"How are your temps?"`, `"Check CPU load"`, `"Check RAM"`), and permitted HA telemetry (`"How warm is the house?"`, `"Which lights are on?"`).
- [ ] Confirm every response carries the **`DETERMINISTIC`** badge, accurate live readings, and **zero** increment to the LLM `OK` inference counter (`#diag-llm-ok`).
- [ ] Ask a privacy-excluded question (`"Is the bedroom light on?"`, `"Check the camera"`) and confirm deterministic refusal with zero LLM invocation.

### C. Local Conversational Inference
- [ ] Ask an open-ended typed question (e.g., `"What are your thoughts on robotics?"`) — confirm **`TYPED`** + **`LOCAL AI`** badge, natural plain-text reply (no Markdown/emojis/stage directions), and updated `LAT` and `OK` counters.
- [ ] Ask an open-ended spoken question (`"Hey Vex, tell me something cool about outer space"`) — confirm **`VOICE`** + **`LOCAL AI`** badge and clean spoken playback.
- [ ] Measure warm vs. cold latency for `qwen3:4b-instruct` and `qwen3:1.7b`; verify cold-start timeouts fall back cleanly to **`FALLBACK`** (`LLM: TIMEOUT`) without crashing or hanging Assist.
- [ ] Confirm an unavailable Ollama endpoint falls back cleanly to **`FALLBACK`** (`LLM: OFFLINE`).
- [ ] Compare conversational quality vs. latency between `qwen3:4b-instruct` (with default `3.2s` vs. optional coordinated `5.5s / 6.5s / 7.5s` preset) and `qwen3:1.7b`.

### D. Personality Profiles & Authenticated Boss Mode Lease
- [ ] Confirm console boots into **`UNKNOWN`** (family-safe default) and never assumes the speaker is Jon or an adult.
- [ ] Test switching between `FAMILY`, `GUEST`, and `JUNIOR_CREW` via `#profile-select` and verify age-appropriate / respectful replies.
- [ ] Test unauthorized Boss Mode activation: wrong owner credential (`401`), `command_token` rejected (`401`), 5 failed attempts trigger rate-limit lockout (`429`), and spoken `"Hey Vex, this is Jon, enable Boss Mode"` leaves voice at `UNKNOWN`.
- [ ] Unlock temporary **`BOSS`** mode on `http://127.0.0.1:5000` with `~/.config/vex/owner_token` — verify visible countdown (`BOSS 15:00`), Boss personality tone, and immediate one-click **`REVERT`** to `UNKNOWN`.
- [ ] Verify automatic lease expiry (e.g., 1-minute test via API or waiting for lease expiry) reverts to `UNKNOWN` and clears Boss memory, and confirm restarting `vex-console.service` reverts to `UNKNOWN`.

### E. Conversation Memory & Isolation
- [ ] On the local console, ask a typed open-ended question followed by a contextual follow-up — confirm `MEM 1/4` increments and follow-up continuity works naturally within the 4-turn / 5-minute TTL bounds.
- [ ] Switch interaction profile (`UNKNOWN -> JUNIOR_CREW` or `BOSS -> UNKNOWN`) — confirm `MEM 0/4` resets immediately with zero topic leakage across profiles.
- [ ] Open a separate browser profile / incognito window to `http://127.0.0.1:5000` while Boss Mode is active in the primary browser — confirm the second browser profile sees `UNKNOWN`, zero Boss countdown, zero Boss turns, and zero Boss memory.
- [ ] Ask consecutive spoken `"Hey Vex"` questions on the Echo Dot — confirm shared voice remains stateless and child-safe.

### F. Physical Voice Lifecycle
- [ ] Confirm every spoken `"Hey Vex"` question yields **exactly one** Echo Dot response (Assist TTS only; zero vocalizer webhook double-speak).
- [ ] Confirm typed console questions with `SPEAK: ON` speak once via the restricted HA vocalizer webhook (`HA ACCEPTED`), and `SPEAK: OFF` stays silent (`MUTED`).
- [ ] Confirm native `/dev/fb1` 480×320 SPI faceplate synchronizes spoken and typed replies, chirps, pagination, and iris expressions cleanly.
- [ ] Confirm legitimate rapid follow-ups (`"Hey Vex, what about RAM?"`) succeed, acoustic echo of Vex's own multi-word reply is suppressed (`ECHO_SUPPRESSED`), `"Hey Vex"` never appears in spoken replies, and duplicate requests are suppressed.

### G. Existing Policies Preserved
- [ ] **Overnight Silence (`00:00–07:00 America/New_York`):** Verify typed and spoken questions record silently in the console (`NIGHT MUTE`, `FP: NIGHT DARK`), `/dev/fb1` stays dark, Echo Dot stays silent with no unwanted fallback announcement, LLM is NOT invoked, and nothing queues for `07:00`.
- [ ] **Daytime Nap Wake:** During a daytime nap (`SLEEPING`), confirm typed and spoken questions wake `/dev/fb1` cleanly.
- [ ] **Simulation Isolation:** Switch to **SIM** and verify typed/spoken replies stay isolated (`SIM MUTED`, zero live bus writes, zero LLM calls, zero physical speech). Switch back to **LIVE**.
- [ ] **Restraining Bolt & Draw Loop:** Verify restraining bolt engagement/disengagement and physical touch/PIR reactions stay authoritative and `/dev/fb1` holds its 8 FPS loop smoothly.

### H. Resource Impact
- [ ] On the Ubuntu server, monitor GPU VRAM/utilization, RAM, and CPU during warm inference (`nvidia-smi`, `free -h`, `uptime`) and confirm existing SMB file shares and hosted web applications remain responsive.
- [ ] On the Raspberry Pi 5, monitor CPU, RSS memory, temperature, cooling fan, and throttling (`ps`, `free -h`, `vcgencmd measure_temp`, `vcgencmd get_throttled`) to confirm low overhead and zero microSD transcript/database files.

### I. Failure & Rollback Verification
- [ ] Stop `vex-ollama-tunnel.service` on the Pi and ask an open-ended question — verify immediate graceful deterministic **`FALLBACK`** (`LLM: OFFLINE`) with zero crash or core disruption.
- [ ] Restart `vex-ollama-tunnel.service` and confirm automatic recovery to `LLM: READY` on the next eligible question.
- [ ] Set `"enabled": false` in `~/.config/vex/llm.json` (or `VEX_ENABLE_LLM=false`) and restart `vex-console.service` — confirm `LLM: OFF` and pure deterministic behavior.
- [ ] Verify VEX 3.2 directory (`~/V-XN-3.2`) and `~/.config/vex/backup-vex32/` remain intact for instant rollback (see below).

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

# Follow live service logs (verify zero tokens, secrets, or conversation transcripts logged)
journalctl -u vex-core.service -u vex-console.service -u vex-ollama-tunnel.service -f
```

---

## Rollback Procedures

### Roll Back from VEX 3.3 to Production VEX 3.2 (Under 60 Seconds)
Because `~/V-XN-3.2` and `~/.config/vex/` production configs were never overwritten, rollback restores VEX 3.2 cleanly:

```bash
# 1. Stop VEX 3.3 services (never run two core instances simultaneously)
sudo systemctl stop vex-console.service vex-core.service

# 2. Restore backed-up VEX 3.2 systemd units (and any drop-in overrides)
sudo cp ~/.config/vex/backup-vex32/vex-core.service /etc/systemd/system/vex-core.service
sudo cp ~/.config/vex/backup-vex32/vex-console.service /etc/systemd/system/vex-console.service

# 3. Reload systemd and restart production VEX 3.2
sudo systemctl daemon-reload
sudo systemctl enable --now vex-core.service vex-console.service
curl -sS http://127.0.0.1:5000/api/health
```
- **Home Assistant Rollback (Only if Coordinated 4B Timeout or `3.3.0` Was Applied):** If you changed the HA `vex_conversation` timeout from `4.0` to `7.5`, open **Settings → Devices & Services → VEX Astromech Conversation → (⋮) Reconfigure** and return **Request Timeout** to `4.0` (leaving the token blank). If you updated `/config/custom_components/vex_conversation`, restore your VEX 3.2 copy if desired (note `3.2.0` and `3.3.0` are wire-compatible). Your existing HA vocalizer automation, read-only monitoring, and `vex-ollama-tunnel.service` remain unaffected.

### Roll Back from VEX 3.2 to Production VEX 3.1
```bash
sudo systemctl stop vex-console.service vex-core.service
sudo cp ~/.config/vex/backup-vex31/vex-core.service /etc/systemd/system/vex-core.service
sudo cp ~/.config/vex/backup-vex31/vex-console.service /etc/systemd/system/vex-console.service
sudo systemctl daemon-reload
sudo systemctl enable --now vex-core.service vex-console.service
```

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
│   ├── app.py                                         # Localhost-only Flask console, session-scoped Boss lease & VoiceIngress lifecycle
│   ├── auth.py                                        # CSRF, loopback/command guard & rate-limited dedicated owner auth
│   ├── conversation.py                                # Deterministic-first conversation engine, phrase boundaries & policies
│   ├── conversation_memory.py                         # Bounded RAM-only, session/profile-isolated short-term memory
│   ├── engine.py                                      # Dual-mode LIVE/SIM diagnostics, conversation, profile & voice orchestrator
│   ├── ha_reader.py                                   # 4-state read-only HA snapshot reader (VEX_ENABLE_HA)
│   ├── hardware.py                                    # Read-only Pi 5 / Debian 13 hardware & sensor collector
│   ├── llm_provider.py                                # Optional loopback-only Ollama /api/generate provider + _DeadlineSocket
│   ├── personality_bridge.py                          # Read-only bridge over messages_m0_4.json + chirps
│   ├── personality_profiles.py                        # 5 deterministic interaction profiles & out-of-model safety policies
│   ├── state_bus.py                                   # Atomic tmpfs state bus, replay-protected command queue & acks
│   ├── vocalizer.py                                   # Independent restricted async speech adapter (ha_webhook preferred)
│   ├── voice_ingress.py                               # Opt-in verified-TLS, IP-allowlisted narrow voice ingress listener
│   ├── requirements.txt                               # Isolated Flask runtime dependency for vex-console.service
│   ├── templates/ & static/                           # Dark sci-fi HUD (1920x1080, mobile & 480x320)
│   └── deploy/                                        # systemd units, tmpfiles.d, kiosk launcher, llm/voice examples & HA integration
├── requirements-test.txt                              # Complete test dependency set (Flask, Pillow, pyserial) for isolated venv testing
└── tests/                                             # Complete VEX 3.0 + Patch 01 + VEX 3.1 + VEX 3.2 + VEX 3.3 test suite
```

This is the Way.
