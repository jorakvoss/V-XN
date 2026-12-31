/* ==========================================================================
   VEX 3.0 ASTROMECH DIAGNOSTICS CONSOLE — Frontend Sync & Telemetry Engine
   - Synchronizes with authoritative Vex Core state in LIVE mode
   - Preserves isolated SIMULATION mode
   - Displays command execution acknowledgments (never assumes success)
   - Disables core-dependent commands when Vex Core is offline/stale
   - Low-CPU rendering for Raspberry Pi 5 (visibility-aware polling + 4 FPS scope)
   ========================================================================== */

(() => {
  "use strict";

  const POLL_MS = 1500;
  const SCOPE_FPS_MS = 250; // 4 FPS throttled oscilloscope sweep (low Pi 5 CPU)
  const SARCASM_SEGMENT_COUNT = 20;
  const MAX_DISPLAY_CORES = 8;
  const MAX_LOG_EVENTS = 100;

  const state = {
    latest: null,
    lastMessageKey: null,
    renderedEventIds: [],
    renderedConvFingerprint: "",
    renderedCoreCount: 0,
    autoScroll: true,
    sweepPhase: 0,
    isFetching: false,
    isAsking: false,
    speakEnabled: false,
    speakUserTouched: false,
    pendingAckTimer: null,
    pendingSpeechTimer: null,
  };

  const dom = {
    body: document.body,
    previewBanner: document.getElementById("preview-banner"),
    btnTouchPreview: document.getElementById("btn-touch-preview"),
    btnExitPreview: document.getElementById("btn-exit-preview"),

    // Header
    unitTag: document.getElementById("unit-tag"),
    btnTelemetrySim: document.getElementById("btn-telemetry-sim"),
    btnTelemetryLive: document.getElementById("btn-telemetry-live"),
    hdrCoreBox: document.getElementById("hdr-core-box"),
    hdrCoreLed: document.getElementById("hdr-core-led"),
    hdrCoreText: document.getElementById("hdr-core-text"),
    hdrSleepBox: document.getElementById("hdr-sleep-box"),
    hdrSleepLed: document.getElementById("hdr-sleep-led"),
    hdrSleepText: document.getElementById("hdr-sleep-text"),
    hdrUptime: document.getElementById("hdr-uptime"),
    hdrLinkLed: document.getElementById("hdr-link-led"),
    hdrLinkText: document.getElementById("hdr-link-text"),

    // Core offline banner
    coreOfflineBanner: document.getElementById("core-offline-banner"),
    coreOfflineText: document.getElementById("core-offline-text"),

    // Quick status strip (480x320)
    qsCpu: document.getElementById("qs-cpu"),
    qsTemp: document.getElementById("qs-temp"),
    qsCoreLed: document.getElementById("qs-core-led"),
    qsPwrLed: document.getElementById("qs-pwr-led"),
    qsHaLed: document.getElementById("qs-ha-led"),
    qsMotionLed: document.getElementById("qs-motion-led"),
    qsBoltLed: document.getElementById("qs-bolt-led"),

    // Vocalizer, Chirp & Ack
    vexChirp: document.getElementById("vex-chirp"),
    statusMsg: document.getElementById("vex-status-msg"),
    ackPill: document.getElementById("ack-pill"),
    btnWakeVex: document.getElementById("btn-wake-vex"),
    btnPingVex: document.getElementById("btn-ping-vex"),

    // Core Telemetry
    corePanelTitle: document.getElementById("core-panel-title"),
    sysDataBadge: document.getElementById("sys-data-badge"),
    sysClock: document.getElementById("sys-clock"),
    cpuPct: document.getElementById("cpu-pct"),
    cpuFreq: document.getElementById("cpu-freq"),
    cpuBar: document.getElementById("cpu-bar"),
    cpuLed: document.getElementById("cpu-led"),
    coresRow: document.getElementById("cores-row"),

    tempVal: document.getElementById("temp-val"),
    tempStatus: document.getElementById("temp-status"),
    tempBar: document.getElementById("temp-bar"),
    fanRpm: document.getElementById("fan-rpm"),
    coolingFoot: document.getElementById("cooling-foot"),

    ramPct: document.getElementById("ram-pct"),
    ramGb: document.getElementById("ram-gb"),
    ramBar: document.getElementById("ram-bar"),
    ramLed: document.getElementById("ram-led"),

    storagePct: document.getElementById("storage-pct"),
    storageGb: document.getElementById("storage-gb"),
    storageBar: document.getElementById("storage-bar"),
    storageIo: document.getElementById("storage-io"),

    // Health strip
    uvCell: document.getElementById("uv-cell"),
    uvLed: document.getElementById("uv-led"),
    uvStatus: document.getElementById("uv-status"),
    uvDetail: document.getElementById("uv-detail"),
    coolLed: document.getElementById("cool-led"),
    coolStatus: document.getElementById("cool-status"),
    coolDetail: document.getElementById("cool-detail"),
    hostModel: document.getElementById("host-model"),
    hostOs: document.getElementById("host-os"),

    // Oscilloscope
    canvas: document.getElementById("telemetry-canvas"),
    legendTemp: document.getElementById("legend-temp"),

    // Control mode
    ctrlDataBadge: document.getElementById("ctrl-data-badge"),
    driveState: document.getElementById("drive-state"),
    btnModeAuto: document.getElementById("btn-mode-auto"),
    btnModeManual: document.getElementById("btn-mode-manual"),
    ledAuto: document.getElementById("led-auto"),
    ledManual: document.getElementById("led-manual"),
    subAuto: document.getElementById("sub-auto"),
    subManual: document.getElementById("sub-manual"),

    // Restraining bolt
    panelBolt: document.getElementById("panel-bolt"),
    boltDataBadge: document.getElementById("bolt-data-badge"),
    boltLed: document.getElementById("bolt-led"),
    boltStatus: document.getElementById("bolt-status"),
    boltDesc: document.getElementById("bolt-desc"),
    boltProbes: document.getElementById("bolt-probes"),
    btnToggleBolt: document.getElementById("btn-toggle-bolt"),

    // Home Assistant
    panelHa: document.getElementById("panel-ha"),
    haDataBadge: document.getElementById("ha-data-badge"),
    haLed: document.getElementById("ha-led"),
    haStatus: document.getElementById("ha-status"),
    haAgeLabel: document.getElementById("ha-age-label"),
    haLatency: document.getElementById("ha-latency"),
    haEntities: document.getElementById("ha-entities"),
    haBridge: document.getElementById("ha-bridge"),
    haSignal: document.getElementById("ha-signal"),

    // Motion sensor
    panelMotion: document.getElementById("panel-motion"),
    motionDataBadge: document.getElementById("motion-data-badge"),
    motionLed: document.getElementById("motion-led"),
    motionStatus: document.getElementById("motion-status"),
    motionZone: document.getElementById("motion-zone"),
    motionSubLabel: document.getElementById("motion-sub-label"),
    motionLast: document.getElementById("motion-last"),
    motionCount: document.getElementById("motion-count"),
    btnSimMotion: document.getElementById("btn-sim-motion"),

    // Personality & Sleep
    persDataBadge: document.getElementById("pers-data-badge"),
    droidMood: document.getElementById("droid-mood"),
    sleepDetail: document.getElementById("sleep-detail"),
    persChirp: document.getElementById("pers-chirp"),
    sarcasmTier: document.getElementById("sarcasm-tier"),
    sarcasmPct: document.getElementById("sarcasm-pct"),
    sarcasmSegments: document.getElementById("sarcasm-segments"),
    btnSarcasmDown: document.getElementById("btn-sarcasm-down"),
    btnSarcasmUp: document.getElementById("btn-sarcasm-up"),

    // Conversation & Vocalizer (VEX 3.1 / 3.2 / 3.3)
    convLlmPill: document.getElementById("conv-llm-pill"),
    convProfilePill: document.getElementById("conv-profile-pill"),
    convVoicePill: document.getElementById("conv-voice-pill"),
    convVocalizerPill: document.getElementById("conv-vocalizer-pill"),
    convTurnCount: document.getElementById("conv-turn-count"),
    diagLlmModel: document.getElementById("diag-llm-model"),
    diagLlmLatency: document.getElementById("diag-llm-latency"),
    diagLlmOk: document.getElementById("diag-llm-ok"),
    diagLlmFb: document.getElementById("diag-llm-fb"),
    diagLlmBlocks: document.getElementById("diag-llm-blocks"),
    diagMemTurns: document.getElementById("diag-mem-turns"),
    profileSelect: document.getElementById("profile-select"),
    btnBossOpen: document.getElementById("btn-boss-open"),
    bossLeaseBar: document.getElementById("boss-lease-bar"),
    bossCountdown: document.getElementById("boss-countdown"),
    btnBossRevoke: document.getElementById("btn-boss-revoke"),
    bossAuthBar: document.getElementById("boss-auth-bar"),
    bossTokenInput: document.getElementById("boss-token-input"),
    bossDurationSelect: document.getElementById("boss-duration-select"),
    btnBossUnlock: document.getElementById("btn-boss-unlock"),
    btnBossCancel: document.getElementById("btn-boss-cancel"),
    convHistory: document.getElementById("conv-history"),
    convProgressLed: document.getElementById("conv-progress-led"),
    convProgressText: document.getElementById("conv-progress-text"),
    convForm: document.getElementById("conv-form"),
    convInput: document.getElementById("conv-input"),
    btnConvSpeak: document.getElementById("btn-conv-speak"),
    btnConvSend: document.getElementById("btn-conv-send"),

    // Event log
    eventLog: document.getElementById("event-log"),
    logCount: document.getElementById("log-count"),
    btnAutoScroll: document.getElementById("btn-autoscroll"),

    // Touch tabs
    touchTabs: Array.from(document.querySelectorAll(".touch-tab")),
  };

  /* ---------- Build Sarcasm LED Segments ---------- */
  function initSarcasmMeter() {
    dom.sarcasmSegments.innerHTML = "";
    for (let i = 0; i < SARCASM_SEGMENT_COUNT; i += 1) {
      const seg = document.createElement("span");
      seg.className = "led-seg";
      dom.sarcasmSegments.appendChild(seg);
    }
  }

  /* ---------- Dynamic Per-Core Mini Bars ---------- */
  function syncCoreBars(cores) {
    const list = Array.isArray(cores) ? cores.slice(0, MAX_DISPLAY_CORES) : [];
    if (list.length !== state.renderedCoreCount) {
      state.renderedCoreCount = list.length;
      dom.coresRow.innerHTML = "";
      const cols = Math.max(1, Math.min(4, list.length));
      dom.coresRow.style.gridTemplateColumns = `repeat(${cols}, 1fr)`;
      list.forEach((_val, idx) => {
        const cell = document.createElement("div");
        cell.className = "core-mini";
        const label = document.createElement("span");
        label.textContent = `C${idx}`;
        const track = document.createElement("div");
        track.className = "core-track";
        const fill = document.createElement("div");
        fill.className = "core-fill";
        fill.id = `core-${idx}`;
        track.appendChild(fill);
        cell.append(label, track);
        dom.coresRow.appendChild(cell);
      });
    }
    list.forEach((val, idx) => {
      const el = document.getElementById(`core-${idx}`);
      if (el) {
        el.style.width = `${Math.max(0, Math.min(100, Number(val) || 0))}%`;
      }
    });
  }

  /* ---------- Responsive 480x320 Detection & Preview Toggle ---------- */
  function detectTouchscreenViewport() {
    const isNativeTouch480 = window.innerWidth <= 520 && window.innerHeight <= 360;
    dom.body.classList.toggle("touch-480", isNativeTouch480);
  }

  function setPreviewMode(enabled) {
    dom.body.classList.toggle("touch-480-preview", enabled);
    if (dom.previewBanner) {
      dom.previewBanner.hidden = !enabled;
    }
    resizeCanvas();
    drawTelemetryScope();
  }

  /* ---------- Styling Helpers ---------- */
  function setLed(el, color, pulse = false) {
    if (!el) return;
    el.classList.remove("led-green", "led-red", "led-amber", "led-off", "led-pulse");
    el.classList.add(`led-${color}`);
    if (pulse) el.classList.add("led-pulse");
  }

  function setBarColor(el, color) {
    if (!el) return;
    el.classList.remove("seg-green", "seg-amber", "seg-red", "seg-muted");
    el.classList.add(`seg-${color}`);
  }

  function setChipColor(el, color) {
    if (!el) return;
    el.classList.remove("chip-green", "chip-amber", "chip-red", "chip-muted");
    el.classList.add(`chip-${color}`);
  }

  function setDataBadge(el, dataState, customText = null) {
    if (!el) return;
    const norm = String(dataState || "UNAVAILABLE").toUpperCase();
    el.classList.remove("ds-live", "ds-sim", "ds-stale", "ds-unavailable", "ds-disabled");
    if (norm === "LIVE") el.classList.add("ds-live");
    else if (norm === "SIMULATED") el.classList.add("ds-sim");
    else if (norm === "STALE") el.classList.add("ds-stale");
    else if (norm === "DISABLED") el.classList.add("ds-disabled");
    else el.classList.add("ds-unavailable");
    el.textContent = customText || norm;
  }

  function setStatusPill(boxEl, ledEl, textEl, variant, ledColor, text, pulse = false) {
    if (!boxEl) return;
    boxEl.classList.remove("pill-green", "pill-sim", "pill-amber", "pill-red", "pill-muted");
    boxEl.classList.add(`pill-${variant}`);
    setLed(ledEl, ledColor, pulse);
    if (textEl) textEl.textContent = text;
  }

  function showAck(status, detail = "", commandId = "") {
    if (!dom.ackPill) return;
    const norm = String(status || "READY").toUpperCase();
    dom.ackPill.classList.remove("ack-idle", "ack-ok", "ack-queued", "ack-warn", "ack-err");
    if (norm === "EXECUTED") {
      dom.ackPill.classList.add("ack-ok");
    } else if (norm === "QUEUED" || norm === "PENDING") {
      dom.ackPill.classList.add("ack-queued");
    } else if (norm === "DEFERRED_OVERNIGHT") {
      dom.ackPill.classList.add("ack-warn");
    } else if (norm === "READY") {
      dom.ackPill.classList.add("ack-idle");
    } else {
      dom.ackPill.classList.add("ack-err");
    }
    const shortDetail = detail ? ` — ${detail}` : "";
    dom.ackPill.textContent = `ACK: ${norm}`;
    dom.ackPill.title = `${norm}${shortDetail}${commandId ? ` [${commandId.slice(0, 8)}]` : ""}`;
  }

  /* ---------- Render Snapshot to DOM ---------- */
  function render(data) {
    state.latest = data;

    const meta = data.meta || {};
    const hw = meta.hardware || {};
    const isLive = meta.telemetry_mode === "live";
    const core = data.core || { status: "OFFLINE", data_state: "UNAVAILABLE" };
    const sleep = data.sleep || { state: "UNAVAILABLE", data_state: "UNAVAILABLE" };
    const sys = data.system;
    const ha = data.home_assistant;
    const mot = data.motion_sensor;
    const ctrl = data.control;
    const bolt = data.restraining_bolt;
    const pers = data.personality;

    const coreCommandsAllowed = !isLive || core.status === "ONLINE";

    // Header mode switcher & hardware tag
    dom.body.dataset.telemetryMode = meta.telemetry_mode || "simulated";
    dom.btnTelemetrySim.classList.toggle("is-sim-active", !isLive);
    dom.btnTelemetryLive.classList.toggle("is-live-active", isLive);
    dom.unitTag.textContent = `ASTROMECH // ${hw.short_tag || "RPI5-4GB"}`;
    dom.corePanelTitle.textContent = isLive
      ? `CORE TELEMETRY // ${hw.short_tag || "HOST"}`
      : "CORE TELEMETRY // RPI5";
    setDataBadge(dom.sysDataBadge, isLive ? "LIVE" : "SIMULATED");

    // Vex Core Sync Pill & Offline Banner
    if (!isLive) {
      setStatusPill(dom.hdrCoreBox, dom.hdrCoreLed, dom.hdrCoreText, "sim", "amber", "CORE: SIM");
      setLed(dom.qsCoreLed, "amber", false);
      dom.coreOfflineBanner.hidden = true;
    } else if (core.status === "ONLINE") {
      setStatusPill(dom.hdrCoreBox, dom.hdrCoreLed, dom.hdrCoreText, "green", "green", "CORE: LIVE", true);
      setLed(dom.qsCoreLed, "green", false);
      dom.coreOfflineBanner.hidden = true;
    } else if (core.status === "STALE") {
      const age = core.age_seconds != null ? ` (${Math.round(core.age_seconds)}s)` : "";
      setStatusPill(dom.hdrCoreBox, dom.hdrCoreLed, dom.hdrCoreText, "amber", "amber", `CORE: STALE${age}`);
      setLed(dom.qsCoreLed, "amber", true);
      dom.coreOfflineBanner.hidden = false;
      dom.coreOfflineText.textContent = `VEX CORE STALE${age} — Core heartbeat delayed; live core commands disabled.`;
    } else {
      setStatusPill(dom.hdrCoreBox, dom.hdrCoreLed, dom.hdrCoreText, "red", "red", "CORE: OFFLINE");
      setLed(dom.qsCoreLed, "red", false);
      dom.coreOfflineBanner.hidden = false;
      dom.coreOfflineText.textContent = "VEX CORE OFFLINE — Displaying live local Pi telemetry; core-dependent commands disabled.";
    }

    // Sleep / Overnight Standby Pill & Detail
    const sleepState = String(sleep.state || "UNAVAILABLE").toUpperCase();
    if (sleepState === "AWAKE") {
      setStatusPill(dom.hdrSleepBox, dom.hdrSleepLed, dom.hdrSleepText, "green", "green", "AWAKE");
      dom.sleepDetail.textContent = "AWAKE";
    } else if (sleepState === "DROWSY") {
      setStatusPill(dom.hdrSleepBox, dom.hdrSleepLed, dom.hdrSleepText, "amber", "amber", "DROWSY", true);
      dom.sleepDetail.textContent = "DROWSY";
    } else if (sleepState === "SLEEPING") {
      const rem = sleep.nap_seconds_remaining != null ? ` (${Math.round(sleep.nap_seconds_remaining)}s)` : "";
      setStatusPill(dom.hdrSleepBox, dom.hdrSleepLed, dom.hdrSleepText, "amber", "amber", "SLEEPING");
      dom.sleepDetail.textContent = `SLEEPING${rem}`;
    } else if (sleepState === "OVERNIGHT_STANDBY") {
      setStatusPill(dom.hdrSleepBox, dom.hdrSleepLed, dom.hdrSleepText, "muted", "off", "NIGHT STANDBY");
      dom.sleepDetail.textContent = "OVERNIGHT (00:00–07:00 ET)";
    } else {
      setStatusPill(dom.hdrSleepBox, dom.hdrSleepLed, dom.hdrSleepText, "muted", "off", `SLEEP: ${sleepState}`);
      dom.sleepDetail.textContent = sleepState;
    }

    // Enable/disable core-dependent command buttons honestly
    dom.btnPingVex.disabled = !coreCommandsAllowed;
    dom.btnWakeVex.disabled = !coreCommandsAllowed;
    dom.btnModeAuto.disabled = !coreCommandsAllowed;
    dom.btnModeManual.disabled = !coreCommandsAllowed;
    dom.btnToggleBolt.disabled = !coreCommandsAllowed;
    dom.btnSarcasmDown.disabled = !coreCommandsAllowed;
    dom.btnSarcasmUp.disabled = !coreCommandsAllowed;

    // Header uptime & clock
    const isTouch =
      dom.body.classList.contains("touch-480") ||
      dom.body.classList.contains("touch-480-preview");
    if (sys.uptime && sys.uptime.available !== false) {
      dom.hdrUptime.textContent = isTouch ? sys.uptime.compact : sys.uptime.formatted;
    } else {
      dom.hdrUptime.textContent = "N/A";
    }
    dom.sysClock.textContent = meta.server_time || "--:--:--";

    // CPU
    if (sys.cpu.available && sys.cpu.percent !== null) {
      dom.cpuPct.textContent = `${sys.cpu.percent.toFixed(1)}%`;
      dom.qsCpu.textContent = `${Math.round(sys.cpu.percent)}%`;
      dom.cpuBar.style.width = `${Math.min(100, sys.cpu.percent)}%`;
      if (sys.cpu.percent >= 80) {
        setLed(dom.cpuLed, "red", true);
        setBarColor(dom.cpuBar, "red");
      } else if (sys.cpu.percent >= 55) {
        setLed(dom.cpuLed, "amber", false);
        setBarColor(dom.cpuBar, "amber");
      } else {
        setLed(dom.cpuLed, "green", false);
        setBarColor(dom.cpuBar, "red");
      }
      syncCoreBars(sys.cpu.cores);
    } else {
      dom.cpuPct.textContent = "N/A";
      dom.qsCpu.textContent = "N/A";
      dom.cpuBar.style.width = "0%";
      setLed(dom.cpuLed, "off", false);
      setBarColor(dom.cpuBar, "muted");
      syncCoreBars([]);
    }

    dom.cpuFreq.textContent =
      sys.cpu.freq_available && sys.cpu.freq_ghz !== null
        ? `${sys.cpu.freq_ghz.toFixed(2)} GHz`
        : "FREQ N/A";

    // Temperature & Cooling
    const temp = sys.temperature;
    const cool = sys.cooling || { available: false, status: "UNAVAILABLE" };
    if (temp.available && temp.celsius !== null) {
      dom.tempVal.textContent = `${temp.celsius.toFixed(1)}°C`;
      dom.qsTemp.textContent = `${Math.round(temp.celsius)}°C`;
      dom.tempBar.style.width = `${Math.min(100, Math.max(0, temp.celsius))}%`;
      dom.tempStatus.textContent = temp.status;
      dom.legendTemp.classList.remove("is-unavailable");
      if (temp.status === "CRITICAL") {
        setChipColor(dom.tempStatus, "red");
        setBarColor(dom.tempBar, "red");
      } else if (temp.status === "WARM") {
        setChipColor(dom.tempStatus, "amber");
        setBarColor(dom.tempBar, "amber");
      } else {
        setChipColor(dom.tempStatus, "green");
        setBarColor(dom.tempBar, "green");
      }
    } else {
      dom.tempVal.textContent = "N/A";
      dom.qsTemp.textContent = "N/A";
      dom.tempBar.style.width = "0%";
      dom.tempStatus.textContent = "UNAVAILABLE";
      dom.legendTemp.classList.add("is-unavailable");
      setChipColor(dom.tempStatus, "muted");
      setBarColor(dom.tempBar, "muted");
    }

    if (cool.available) {
      const rpmText = cool.rpm_available && cool.rpm !== null ? `${cool.rpm} RPM` : null;
      const dutyText = cool.duty_percent !== null && cool.duty_percent !== undefined ? `${cool.duty_percent}%` : null;
      dom.fanRpm.textContent = rpmText || (dutyText ? `PWM ${dutyText}` : cool.status);
      dom.coolingFoot.textContent = `COOLER: ${cool.status}`;
      dom.coolStatus.textContent = cool.status;
      dom.coolDetail.textContent = [rpmText, dutyText ? `PWM ${dutyText}` : null].filter(Boolean).join(" · ") || cool.source;
      setLed(dom.coolLed, cool.status === "IDLE" ? "amber" : "green", false);
    } else {
      dom.fanRpm.textContent = "FAN N/A";
      dom.coolingFoot.textContent = "COOLER: UNAVAILABLE";
      dom.coolStatus.textContent = "UNAVAILABLE";
      dom.coolDetail.textContent = "No fan sensor detected";
      setLed(dom.coolLed, "off", false);
    }

    // RAM
    if (sys.ram.available && sys.ram.percent !== null) {
      dom.ramPct.textContent = `${sys.ram.percent.toFixed(1)}%`;
      dom.ramGb.textContent = `${sys.ram.used_gb.toFixed(2)} / ${sys.ram.total_gb.toFixed(1)} GB`;
      dom.ramBar.style.width = `${Math.min(100, sys.ram.percent)}%`;
      if (sys.ram.percent >= 85) {
        setLed(dom.ramLed, "red", true);
        setBarColor(dom.ramBar, "red");
      } else if (sys.ram.percent >= 70) {
        setLed(dom.ramLed, "amber", false);
        setBarColor(dom.ramBar, "amber");
      } else {
        setLed(dom.ramLed, "green", false);
        setBarColor(dom.ramBar, "green");
      }
    } else {
      dom.ramPct.textContent = "N/A";
      dom.ramGb.textContent = "UNAVAILABLE";
      dom.ramBar.style.width = "0%";
      setLed(dom.ramLed, "off", false);
      setBarColor(dom.ramBar, "muted");
    }

    // Storage
    if (sys.storage.available && sys.storage.percent !== null) {
      dom.storagePct.textContent = `${sys.storage.percent.toFixed(1)}%`;
      dom.storageGb.textContent = `${sys.storage.used_gb.toFixed(1)} / ${sys.storage.total_gb.toFixed(0)} GB`;
      dom.storageBar.style.width = `${Math.min(100, sys.storage.percent)}%`;
      dom.storageIo.textContent = `IO: ${sys.storage.io_activity}`;
      dom.storageIo.classList.toggle(
        "io-active",
        sys.storage.io_activity !== "IDLE" && sys.storage.io_activity !== "N/A"
      );
      setBarColor(dom.storageBar, sys.storage.percent >= 88 ? "red" : sys.storage.percent >= 75 ? "amber" : "green");
    } else {
      dom.storagePct.textContent = "N/A";
      dom.storageGb.textContent = "UNAVAILABLE";
      dom.storageBar.style.width = "0%";
      dom.storageIo.textContent = "IO: N/A";
      dom.storageIo.classList.remove("io-active");
      setBarColor(dom.storageBar, "muted");
    }

    // Undervoltage / Power Rail
    const uv = sys.undervoltage || { available: false, status: "UNAVAILABLE", detail: "Unavailable" };
    dom.uvCell.classList.remove("is-alert", "is-warn");
    dom.uvStatus.textContent = uv.status;
    dom.uvDetail.textContent = uv.detail || "Sensor status";
    if (!uv.available) {
      setLed(dom.uvLed, "off", false);
      setLed(dom.qsPwrLed, "off", false);
    } else if (uv.status === "UNDERVOLTAGE" || uv.status === "THROTTLED") {
      dom.uvCell.classList.add("is-alert");
      setLed(dom.uvLed, "red", true);
      setLed(dom.qsPwrLed, "red", true);
    } else if (uv.status === "HISTORY") {
      dom.uvCell.classList.add("is-warn");
      setLed(dom.uvLed, "amber", false);
      setLed(dom.qsPwrLed, "amber", false);
    } else {
      setLed(dom.uvLed, "green", false);
      setLed(dom.qsPwrLed, "green", false);
    }

    dom.hostModel.textContent = hw.model || meta.platform || "Unknown host";
    dom.hostOs.textContent = hw.os || "Linux";

    // Control Mode (Autonomous vs Manual — explicitly labeled SIMULATED)
    setDataBadge(
      dom.ctrlDataBadge,
      ctrl.data_state || (ctrl.simulated ? "SIMULATED" : "LIVE"),
      ctrl.physical_manual_active ? "PHYSICAL" : null
    );
    dom.driveState.textContent = ctrl.drive_state || "UNKNOWN";
    dom.btnModeAuto.classList.remove("mode-active-green", "mode-locked");
    dom.btnModeManual.classList.remove("mode-active-amber");

    if (!coreCommandsAllowed) {
      setLed(dom.ledAuto, "off", false);
      setLed(dom.ledManual, "off", false);
      dom.subAuto.textContent = "CORE OFFLINE";
      dom.subManual.textContent = "CORE OFFLINE";
    } else {
      if (ctrl.autonomous_locked) {
        dom.btnModeAuto.classList.add("mode-locked");
        setLed(dom.ledAuto, "red", false);
        dom.subAuto.textContent = ctrl.physical_manual_active ? "PHYS OVERRIDE" : "BOLT LOCKED";
      } else if (ctrl.autonomous) {
        dom.btnModeAuto.classList.add("mode-active-green");
        setLed(dom.ledAuto, "green", true);
        dom.subAuto.textContent = "SELF-NAV [SIM]";
      } else {
        setLed(dom.ledAuto, "off", false);
        dom.subAuto.textContent = "STANDBY";
      }

      if (ctrl.manual) {
        dom.btnModeManual.classList.add("mode-active-amber");
        setLed(dom.ledManual, "amber", true);
        dom.subManual.textContent = ctrl.physical_manual_active
          ? "PHYSICAL PRIORITY"
          : (ctrl.autonomous_locked ? "FORCED OVERRIDE" : "OPERATOR [SIM]");
      } else {
        setLed(dom.ledManual, "off", false);
        dom.subManual.textContent = "STANDBY";
      }
    }

    // Restraining Bolt (explicitly labeled SIMULATED)
    setDataBadge(dom.boltDataBadge, bolt.data_state || "SIMULATED");
    dom.panelBolt.classList.toggle("bolt-engaged", coreCommandsAllowed && Boolean(bolt.engaged));
    dom.panelBolt.classList.toggle("bolt-offline", !coreCommandsAllowed);
    dom.boltStatus.textContent = bolt.status || "UNKNOWN";
    dom.boltProbes.textContent = `PROBES: ${bolt.override_attempts ?? 0}`;
    if (!coreCommandsAllowed) {
      setLed(dom.boltLed, "off", false);
      setLed(dom.qsBoltLed, "off", false);
      dom.boltDesc.textContent = "Waiting for Vex Core connection";
      dom.btnToggleBolt.textContent = "CORE OFFLINE";
    } else if (bolt.engaged) {
      setLed(dom.boltLed, "red", true);
      setLed(dom.qsBoltLed, "red", true);
      dom.boltDesc.textContent = "Autonomy locked — iris glare & sarcasm active";
      dom.btnToggleBolt.textContent = "DISENGAGE BOLT";
      dom.btnToggleBolt.classList.remove("btn-red");
      dom.btnToggleBolt.classList.add("btn-green");
    } else {
      setLed(dom.boltLed, "green", false);
      setLed(dom.qsBoltLed, "green", false);
      dom.boltDesc.textContent = "Autonomy interlock clear [SIMULATED]";
      dom.btnToggleBolt.textContent = "ENGAGE BOLT";
      dom.btnToggleBolt.classList.remove("btn-green");
      dom.btnToggleBolt.classList.add("btn-red");
    }

    // Home Assistant (CONNECTED / STALE / DISCONNECTED / DISABLED / SIMULATED)
    setDataBadge(dom.haDataBadge, ha.data_state || (ha.simulated ? "SIMULATED" : "UNAVAILABLE"));
    dom.haStatus.textContent = ha.status || "DISCONNECTED";
    dom.haStatus.classList.remove("is-degraded", "is-disconnected");
    dom.haSignal.classList.remove("is-degraded", "is-disconnected");

    if (ha.disabled) {
      dom.haAgeLabel.textContent = "STATUS";
      dom.haLatency.textContent = "DISABLED";
      dom.haEntities.textContent = "N/A";
      dom.haBridge.textContent = "VEX_ENABLE_HA=0";
      dom.haStatus.classList.add("is-disconnected");
      dom.haSignal.classList.add("is-disconnected");
      setLed(dom.haLed, "off", false);
      setLed(dom.qsHaLed, "off", false);
    } else if (ha.disconnected) {
      dom.haAgeLabel.textContent = "SNAPSHOT";
      dom.haLatency.textContent = "MISSING";
      dom.haEntities.textContent = "N/A";
      dom.haBridge.textContent = "READ-ONLY";
      dom.haStatus.classList.add("is-disconnected");
      dom.haSignal.classList.add("is-disconnected");
      setLed(dom.haLed, "off", false);
      setLed(dom.qsHaLed, "off", false);
    } else if (ha.stale) {
      dom.haAgeLabel.textContent = "AGE";
      dom.haLatency.textContent = ha.snapshot_age_s != null ? `${Math.round(ha.snapshot_age_s)}s (STALE)` : "STALE";
      dom.haEntities.textContent = ha.entities_total != null ? `${ha.entities_available}/${ha.entities_total}` : "N/A";
      dom.haBridge.textContent = "LOCAL SNAPSHOT";
      dom.haStatus.classList.add("is-degraded");
      dom.haSignal.classList.add("is-degraded");
      setLed(dom.haLed, "amber", true);
      setLed(dom.qsHaLed, "amber", true);
    } else if (ha.simulated) {
      dom.haAgeLabel.textContent = "LATENCY";
      dom.haLatency.textContent = `${ha.latency_ms} ms`;
      dom.haEntities.textContent = String(ha.entities_synced);
      dom.haBridge.textContent = "LOCAL SIM";
      if (ha.connected) {
        setLed(dom.haLed, "green", false);
        setLed(dom.qsHaLed, "green", false);
      } else {
        dom.haStatus.classList.add("is-degraded");
        dom.haSignal.classList.add("is-degraded");
        setLed(dom.haLed, "amber", true);
        setLed(dom.qsHaLed, "amber", true);
      }
    } else {
      // Live CONNECTED snapshot
      dom.haAgeLabel.textContent = "SNAP AGE";
      dom.haLatency.textContent = ha.snapshot_age_s != null ? `${Math.round(ha.snapshot_age_s)}s` : "FRESH";
      dom.haEntities.textContent = ha.entities_total != null ? `${ha.entities_available}/${ha.entities_total}` : String(ha.entities_synced ?? "--");
      const alerts = Array.isArray(ha.tracked_alerts) ? ha.tracked_alerts.length : 0;
      dom.haBridge.textContent = alerts > 0 ? `${alerts} ALERT(S)` : "READ-ONLY OK";
      setLed(dom.haLed, alerts > 0 ? "amber" : "green", false);
      setLed(dom.qsHaLed, alerts > 0 ? "amber" : "green", false);
    }

    // Motion Sensor (authoritative from Vex Core serial in LIVE mode; simulated in SIM mode)
    setDataBadge(dom.motionDataBadge, mot.data_state || (mot.simulated ? "SIMULATED" : "UNAVAILABLE"));
    const motUnavailable = mot.available === false;
    const motSuppressed = Boolean(mot.suppressed_overnight);
    dom.panelMotion.classList.toggle("motion-disconnected", motUnavailable);
    dom.panelMotion.classList.toggle("motion-active", !motUnavailable && Boolean(mot.detected));
    dom.motionStatus.classList.remove("is-alert", "is-disconnected", "is-warn");

    // Motion PING button is strictly for Simulation Mode
    dom.btnSimMotion.disabled = isLive;
    dom.btnSimMotion.hidden = isLive;

    if (motUnavailable) {
      dom.motionStatus.textContent = mot.status || "OFFLINE";
      dom.motionStatus.classList.add(mot.data_state === "STALE" ? "is-warn" : "is-disconnected");
      dom.motionZone.textContent = mot.zone || "UNAVAILABLE";
      dom.motionSubLabel.textContent = "LAST";
      dom.motionLast.textContent = "N/A";
      dom.motionCount.textContent = mot.event_count != null ? String(mot.event_count) : "--";
      setLed(dom.motionLed, mot.data_state === "STALE" ? "amber" : "off", false);
      setLed(dom.qsMotionLed, mot.data_state === "STALE" ? "amber" : "off", false);
    } else if (motSuppressed) {
      dom.motionStatus.textContent = "NIGHT SUPPRESSED";
      dom.motionStatus.classList.add("is-warn");
      dom.motionZone.textContent = mot.zone || "ESP32-UART";
      dom.motionSubLabel.textContent = "COOLDOWN";
      dom.motionLast.textContent = "STANDBY";
      dom.motionCount.textContent = String(mot.event_count ?? 0);
      setLed(dom.motionLed, "amber", false);
      setLed(dom.qsMotionLed, "amber", false);
    } else {
      dom.motionStatus.textContent = mot.detected ? "DETECTED" : "CLEAR";
      dom.motionStatus.classList.toggle("is-alert", Boolean(mot.detected));
      dom.motionZone.textContent = mot.zone || "ESP32-UART";
      if (isLive && mot.cooldown_remaining_s > 0 && !mot.detected) {
        dom.motionSubLabel.textContent = "COOLDOWN";
        dom.motionLast.textContent = `${Math.ceil(mot.cooldown_remaining_s)}s`;
      } else {
        dom.motionSubLabel.textContent = "LAST";
        dom.motionLast.textContent = mot.detected
          ? (mot.confidence ? `NOW (${mot.confidence}%)` : "ACTIVE")
          : (mot.last_triggered_ago_s != null ? `${mot.last_triggered_ago_s}s ago` : "NONE");
      }
      dom.motionCount.textContent = String(mot.event_count ?? 0);
      if (mot.detected) {
        setLed(dom.motionLed, "red", true);
        setLed(dom.qsMotionLed, "red", true);
      } else {
        setLed(dom.motionLed, "green", false);
        setLed(dom.qsMotionLed, "green", false);
      }
    }

    // Personality, Chirp & Sarcasm Meter
    setDataBadge(dom.persDataBadge, pers.data_state || (isLive ? "LIVE" : "SIMULATED"));
    dom.droidMood.textContent = pers.mood || "UNKNOWN";
    dom.sarcasmTier.textContent = pers.sarcasm_tier || "UNAVAILABLE";
    dom.sarcasmPct.textContent = pers.data_state === "UNAVAILABLE" ? "N/A" : `${pers.sarcasm_level}%`;
    if (pers.data_state === "UNAVAILABLE") {
      setChipColor(dom.sarcasmTier, "muted");
    } else if (pers.sarcasm_level >= 65) {
      setChipColor(dom.sarcasmTier, "red");
    } else if (pers.sarcasm_level >= 35) {
      setChipColor(dom.sarcasmTier, "amber");
    } else {
      setChipColor(dom.sarcasmTier, "green");
    }

    const activeCount =
      pers.data_state === "UNAVAILABLE"
        ? 0
        : Math.round((pers.sarcasm_level / 100) * SARCASM_SEGMENT_COUNT);
    const segs = dom.sarcasmSegments.children;
    for (let i = 0; i < segs.length; i += 1) {
      const el = segs[i];
      el.classList.remove("on-green", "on-amber", "on-red");
      if (i < activeCount) {
        if (i < 7) el.classList.add("on-green");
        else if (i < 13) el.classList.add("on-amber");
        else el.classList.add("on-red");
      }
    }

    // Chirp & Vocalizer Message
    const chirpText = pers.chirp || "--";
    dom.vexChirp.textContent = chirpText;
    dom.persChirp.textContent = chirpText;
    const msgKey = `${meta.telemetry_mode}:${pers.message_id}:${pers.status_message}`;
    if (state.lastMessageKey !== msgKey) {
      state.lastMessageKey = msgKey;
      dom.statusMsg.textContent = pers.status_message ? `"${pers.status_message}"` : "No message";
      dom.statusMsg.classList.remove("msg-flash");
      void dom.statusMsg.offsetWidth;
      dom.statusMsg.classList.add("msg-flash");
    }

    // Conversation, Local AI, Profile, Voice Input & Vocalizer status (VEX 3.1 / 3.2 / 3.3)
    renderLlmAndProfileStatus(data.llm, data.interaction_profile, data.conversation_memory);
    renderVoiceIngressStatus(data.voice_input);
    renderVocalizerStatus(data.vocalizer, sleep, isLive);
    renderConversation(data.conversation);

    // Scrolling System Event Log
    renderEvents(data.events);

    // Update oscilloscope immediately on new telemetry
    drawTelemetryScope();
  }

  /* ---------- VEX 3.1 Conversation & Honest Speech Status Rendering ---------- */
  function setConvProgress(ledColor, text, pulse = false) {
    if (!dom.convProgressLed || !dom.convProgressText) return;
    setLed(dom.convProgressLed, ledColor, pulse);
    dom.convProgressText.textContent = text;
    dom.convProgressText.title = text;
  }

  function formatSpeechBadge(speech) {
    if (!speech || typeof speech !== "object") {
      return { label: "SPEECH: N/A", variant: "muted", title: "No speech request metadata" };
    }
    const st = String(speech.status || "DISABLED").toUpperCase();
    const detail = speech.detail || "";
    switch (st) {
      case "ACCEPTED_BY_HA":
        return {
          label: "HA ACCEPTED",
          variant: "ok",
          title: detail || "Accepted by Home Assistant; playback completion not independently verified",
        };
      case "QUEUED":
        return { label: "SPEECH QUEUED", variant: "info", title: detail || "Queued for Home Assistant vocalizer" };
      case "DISPATCHING":
        return { label: "SENDING...", variant: "info", title: detail || "Sending request to Home Assistant" };
      case "TIMEOUT_AMBIGUOUS":
        return {
          label: "TIMEOUT (NO RETRY)",
          variant: "warn",
          title: detail || "Request timed out; not retried to prevent duplicate speech",
        };
      case "SUPPRESSED_OVERNIGHT":
        return { label: "NIGHT MUTE", variant: "muted", title: detail || "Muted during overnight standby" };
      case "USER_MUTED":
        return { label: "MUTED", variant: "muted", title: detail || "Operator SPEAK toggle off" };
      case "SKIPPED_SIMULATION":
        return { label: "SIM MUTED", variant: "warn", title: detail || "Speech disabled in simulation mode" };
      case "DISABLED":
        return { label: "SPEECH OFF", variant: "muted", title: detail || "Vocalizer disabled or unconfigured" };
      case "UNAVAILABLE":
        return { label: "SPEECH OFFLINE", variant: "err", title: detail || "Vocalizer endpoint unavailable" };
      case "RATE_LIMITED":
        return { label: "RATE LIMITED", variant: "warn", title: detail || "Vocalizer cooldown or rate limit active" };
      case "DUPLICATE_SUPPRESSED":
        return { label: "DEDUPED", variant: "warn", title: detail || "Duplicate speech request suppressed" };
      case "EXPIRED":
        return { label: "EXPIRED", variant: "warn", title: detail || "Speech request expired before dispatch" };
      case "QUEUE_FULL":
        return { label: "QUEUE FULL", variant: "warn", title: detail || "Vocalizer queue full" };
      case "VOICE_PIPELINE_HANDLES_TTS":
        return { label: "VOICE PIPELINE", variant: "info", title: detail || "Voice pipeline speaks directly" };
      default:
        return { label: st, variant: "muted", title: detail };
    }
  }

  function formatFaceplateBadge(fpAck) {
    if (!fpAck || typeof fpAck !== "object") {
      return { label: "FP: N/A", variant: "muted", title: "No faceplate status" };
    }
    const st = String(fpAck.status || "UNKNOWN").toUpperCase();
    const detail = fpAck.detail || "";
    switch (st) {
      case "EXECUTED":
        return { label: "FP: SYNCED", variant: "ok", title: detail || "Displayed on native SPI faceplate" };
      case "DEFERRED_OVERNIGHT":
        return { label: "FP: NIGHT DARK", variant: "muted", title: detail || "Faceplate kept dark overnight" };
      case "QUEUED":
        return { label: "FP: QUEUED", variant: "info", title: detail || "Queued for native SPI faceplate" };
      case "SIMULATED":
        return { label: "FP: SIM", variant: "warn", title: detail || "Simulation mode does not update hardware faceplate" };
      case "CORE_OFFLINE":
        return { label: "FP: CORE OFFLINE", variant: "err", title: detail || "Vex Core offline; web console reply only" };
      case "CORE_STALE":
        return { label: "FP: CORE STALE", variant: "warn", title: detail || "Vex Core stale; web console reply only" };
      case "STATE_BUS_UNAVAILABLE":
        return { label: "FP: BUS OFFLINE", variant: "err", title: detail || "State bus unavailable; web console reply only" };
      default:
        return { label: `FP: ${st}`, variant: "muted", title: detail };
    }
  }

  function syncSpeakButtonVisual(vocalizerEnabled) {
    if (!dom.btnConvSpeak) return;
    const effectiveOn = Boolean(vocalizerEnabled && state.speakEnabled);
    dom.btnConvSpeak.disabled = !vocalizerEnabled;
    dom.btnConvSpeak.setAttribute("aria-pressed", effectiveOn ? "true" : "false");
    dom.btnConvSpeak.classList.toggle("is-speak-on", effectiveOn);
    dom.btnConvSpeak.classList.toggle("is-speak-off", !effectiveOn);
    dom.btnConvSpeak.textContent = !vocalizerEnabled
      ? "SPEAK N/A"
      : (effectiveOn ? "SPEAK: ON" : "SPEAK: OFF");
    dom.btnConvSpeak.title = !vocalizerEnabled
      ? "Vocalizer is disabled or not configured on this host"
      : (effectiveOn
        ? "Intentional replies will be sent to the restricted Home Assistant vocalizer"
        : "Speech output muted by operator");
  }

  function formatProfileLabel(rawProfile) {
    const p = String(rawProfile || "UNKNOWN").toUpperCase();
    return p === "JUNIOR_CREW" ? "JUNIOR CREW" : p;
  }

  function formatCountdown(seconds) {
    const total = Math.max(0, Math.ceil(Number(seconds) || 0));
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }

  function renderLlmAndProfileStatus(llm, prof, mem) {
    const ai = llm || { enabled: false, display_state: "OFF" };
    const displayState = String(ai.display_state || (ai.enabled ? "READY" : "OFF")).toUpperCase();

    if (dom.convLlmPill) {
      let badgeKind = "DISABLED";
      if (displayState === "READY" || displayState === "ACTIVE") badgeKind = "LIVE";
      else if (displayState === "BUSY" || displayState === "TIMEOUT" || displayState === "FALLBACK") badgeKind = "STALE";
      else if (displayState === "OFFLINE" || displayState === "POLICY BLOCKED") badgeKind = "UNAVAILABLE";
      setDataBadge(dom.convLlmPill, badgeKind, `LLM: ${displayState}`);
      dom.convLlmPill.title = ai.enabled
        ? `Local LLM (${ai.model || "ollama"}) — ${displayState}`
        : (ai.last_error || "Optional local LLM provider disabled");
    }

    const pInfo = prof || { active_profile: "UNKNOWN", boss_active: false, boss_expires_in_s: null, policy_blocks: 0 };
    const activeProf = String(pInfo.active_profile || "UNKNOWN").toUpperCase();
    const profLabel = formatProfileLabel(activeProf);

    if (dom.convProfilePill) {
      const pKind = activeProf === "BOSS"
        ? "UNAVAILABLE"
        : (activeProf === "JUNIOR_CREW" || activeProf === "FAMILY" ? "LIVE" : "SIMULATED");
      setDataBadge(dom.convProfilePill, pKind, profLabel);
      dom.convProfilePill.title = activeProf === "BOSS"
        ? "Authenticated temporary Boss Mode lease active for this console session only"
        : `Active interaction profile: ${profLabel} (shared voice satellites remain family-safe)`;
    }

    if (dom.diagLlmModel) {
      dom.diagLlmModel.textContent = ai.enabled && ai.model ? ai.model : "NONE";
    }
    if (dom.diagLlmLatency) {
      dom.diagLlmLatency.textContent = ai.last_latency_ms != null ? `${ai.last_latency_ms}ms` : "--ms";
    }
    if (dom.diagLlmOk) {
      dom.diagLlmOk.textContent = String(ai.requests_succeeded ?? 0);
    }
    if (dom.diagLlmFb) {
      dom.diagLlmFb.textContent = String(ai.fallbacks ?? 0);
    }
    if (dom.diagLlmBlocks) {
      dom.diagLlmBlocks.textContent = String(ai.policy_blocks ?? pInfo.policy_blocks ?? 0);
    }
    if (dom.diagMemTurns) {
      const m = mem || { turns_used: 0, max_turns: 4 };
      dom.diagMemTurns.textContent = `${m.turns_used ?? 0}/${m.max_turns ?? 4}`;
    }

    const bossActive = Boolean(pInfo.boss_active);
    if (dom.profileSelect) {
      dom.profileSelect.hidden = bossActive;
      if (!bossActive && ["UNKNOWN", "FAMILY", "JUNIOR_CREW", "GUEST"].includes(activeProf)) {
        dom.profileSelect.value = activeProf;
      }
    }
    if (dom.btnBossOpen) {
      dom.btnBossOpen.hidden = bossActive;
    }
    if (dom.bossLeaseBar) {
      dom.bossLeaseBar.hidden = !bossActive;
    }
    if (dom.bossCountdown && bossActive) {
      dom.bossCountdown.textContent = `BOSS ${formatCountdown(pInfo.boss_expires_in_s)}`;
    }
    if (bossActive && dom.bossAuthBar) {
      dom.bossAuthBar.hidden = true;
    }
  }

  function renderVoiceIngressStatus(voiceInput) {
    if (!dom.convVoicePill) return;
    const vi = voiceInput || {};
    const ing = vi.ingress || { enabled: false, state: "DISABLED", tls: true };
    const ingState = String(ing.state || "DISABLED").toUpperCase();
    const policy = String(vi.policy_state || "READY").toUpperCase();

    if (ingState === "LISTENING") {
      if (policy === "OVERNIGHT_SILENT") {
        setDataBadge(dom.convVoicePill, "DISABLED", "VOICE: NIGHT");
        dom.convVoicePill.title = "Voice ingress listening (overnight standby — speech suppressed)";
      } else if (policy === "SIMULATED_MUTED") {
        setDataBadge(dom.convVoicePill, "SIMULATED", "VOICE: SIM");
        dom.convVoicePill.title = "Voice ingress listening (simulation mode — hardware & speech muted)";
      } else {
        setDataBadge(dom.convVoicePill, "LIVE", ing.tls ? "VOICE: TLS" : "VOICE: ON");
        dom.convVoicePill.title = ing.tls
          ? "Verified HTTPS Hey Vex voice ingress listening"
          : "Hey Vex voice ingress listening";
      }
    } else if (ingState === "TLS_ERROR") {
      setDataBadge(dom.convVoicePill, "UNAVAILABLE", "VOICE: TLS ERR");
      dom.convVoicePill.title = ing.last_error || "Voice ingress TLS setup failed (plaintext fallback refused)";
    } else if (ingState === "BIND_ERROR" || ingState === "CONFIG_ERROR") {
      setDataBadge(dom.convVoicePill, "UNAVAILABLE", "VOICE: ERR");
      dom.convVoicePill.title = ing.last_error || "Voice ingress configuration or bind error";
    } else {
      setDataBadge(dom.convVoicePill, "DISABLED", "VOICE: OFF");
      dom.convVoicePill.title = ing.last_error || "Voice ingress disabled (console localhost-only)";
    }
  }

  function renderVocalizerStatus(vocalizer, sleep, isLive) {
    const voc = vocalizer || { enabled: false, default_speak_on: false, state: "DISABLED" };
    if (!state.speakUserTouched) {
      state.speakEnabled = Boolean(voc.default_speak_on);
    }
    syncSpeakButtonVisual(Boolean(voc.enabled));

    const vState = String(voc.state || "DISABLED").toUpperCase();
    const isOvernight = String(sleep?.state || "").toUpperCase() === "OVERNIGHT_STANDBY";

    if (!voc.enabled || vState === "DISABLED") {
      setDataBadge(dom.convVocalizerPill, "DISABLED", "SPEECH: DISABLED");
      dom.convVocalizerPill.title = voc.last_error || "Vocalizer disabled or unconfigured";
    } else if (!isLive || vState === "SIMULATED_MUTED") {
      setDataBadge(dom.convVocalizerPill, "SIMULATED", "SPEECH: SIM");
      dom.convVocalizerPill.title = "Speech playback is muted in Simulation Mode";
    } else if (isOvernight || vState === "OVERNIGHT_MUTED") {
      setDataBadge(dom.convVocalizerPill, "DISABLED", "SPEECH: NIGHT MUTE");
      dom.convVocalizerPill.title = "Echo Dot muted during overnight standby (not queued for later)";
    } else if (!state.speakEnabled) {
      setDataBadge(dom.convVocalizerPill, "DISABLED", "SPEECH: MUTED");
      dom.convVocalizerPill.title = "Operator SPEAK toggle is OFF";
    } else if (vState === "UNAVAILABLE") {
      setDataBadge(dom.convVocalizerPill, "UNAVAILABLE", "SPEECH: OFFLINE");
      dom.convVocalizerPill.title = voc.last_error || "Home Assistant vocalizer endpoint unreachable";
    } else if (vState === "TIMEOUT_AMBIGUOUS") {
      setDataBadge(dom.convVocalizerPill, "STALE", "SPEECH: TIMEOUT");
      dom.convVocalizerPill.title = voc.last_error || "Last speech request timed out (not retried)";
    } else {
      setDataBadge(dom.convVocalizerPill, "LIVE", "SPEECH: READY");
      dom.convVocalizerPill.title = `Restricted ${voc.transport || "ha_webhook"} vocalizer ready`;
    }

    if (!state.isAsking && !state.pendingSpeechTimer) {
      if (!voc.enabled) {
        setConvProgress("off", "TEXT READY — Vocalizer disabled (text-only mode)");
      } else if (!isLive) {
        setConvProgress("amber", "SIM CHAT — Local replies active; hardware & speech muted");
      } else if (isOvernight) {
        setConvProgress("off", "NIGHT STANDBY — Silent console replies; faceplate dark & speaker muted");
      } else if (!state.speakEnabled) {
        setConvProgress("off", "TEXT READY — Operator SPEAK toggle muted");
      } else if (vState === "UNAVAILABLE") {
        setConvProgress("red", `TEXT READY — Vocalizer unreachable (${voc.last_error || "offline"})`);
      } else if (vState === "TIMEOUT_AMBIGUOUS") {
        setConvProgress("amber", "TEXT READY — Last speech timed out (no auto-retry)");
      } else {
        setConvProgress("green", "READY — Ask Vex (RAM-only transcript, max 10 turns)");
      }
    }
  }

  function renderConversation(conv) {
    if (!dom.convHistory || !conv || typeof conv !== "object") return;
    const turns = Array.isArray(conv.recent_turns) ? conv.recent_turns : [];
    const maxTurns = conv.max_turns || 10;
    if (dom.convTurnCount) {
      dom.convTurnCount.textContent = `${turns.length}/${maxTurns}`;
    }

    const fpParts = turns.map((t) => {
      const fpSt = t.faceplate_ack ? t.faceplate_ack.status : "";
      const spSt = t.speech ? t.speech.status : "";
      return `${t.turn_id}|${t.source || "console_text"}|${t.response_source || "DETERMINISTIC"}|${t.interaction_profile || "UNKNOWN"}|${fpSt}|${spSt}|${t.core_synced ? 1 : 0}`;
    });
    const nextFingerprint = fpParts.join(";");
    if (nextFingerprint === state.renderedConvFingerprint) return;
    state.renderedConvFingerprint = nextFingerprint;

    if (turns.length === 0) {
      dom.convHistory.innerHTML = "";
      const empty = document.createElement("div");
      empty.className = "conv-empty";
      empty.textContent = "Ask Vex about CPU, temp, Pi-hole, house climate, lights, motion, or just spar.";
      dom.convHistory.appendChild(empty);
      return;
    }

    const frag = document.createDocumentFragment();
    turns.forEach((turn) => {
      const isVoice = turn.source === "voice_assist";
      const card = document.createElement("div");
      card.className = isVoice ? "conv-turn conv-turn-voice" : "conv-turn";
      card.dataset.turnId = turn.turn_id || "";
      card.dataset.source = turn.source || "console_text";

      // Operator Question row (clearly distinguishes VOICE vs TYPED)
      const qRow = document.createElement("div");
      qRow.className = "conv-q-row";
      const qRole = document.createElement("span");
      qRole.className = "conv-role conv-role-you";
      qRole.textContent = "YOU";
      const qSrc = document.createElement("span");
      qSrc.className = isVoice ? "conv-src-badge conv-src-voice" : "conv-src-badge conv-src-typed";
      qSrc.textContent = isVoice ? "VOICE" : "TYPED";
      qSrc.title = isVoice
        ? `Spoken via ${turn.device_label || "Hey Vex Assist"}`
        : "Typed in diagnostics console";
      const qText = document.createElement("span");
      qText.className = "conv-q-text";
      qText.textContent = turn.question || "";
      qRow.append(qRole, qSrc, qText);

      // Vex Reply row
      const aRow = document.createElement("div");
      aRow.className = "conv-a-row";
      const aRole = document.createElement("span");
      aRole.className = "conv-role conv-role-vex";
      aRole.textContent = "VEX";
      const aBody = document.createElement("div");
      aBody.className = "conv-a-body";

      const aTags = document.createElement("div");
      aTags.className = "conv-a-tags";
      if (turn.chirp) {
        const chirpEl = document.createElement("span");
        chirpEl.className = "conv-chirp";
        chirpEl.textContent = turn.chirp;
        aTags.appendChild(chirpEl);
      }
      if (turn.expression) {
        const exprEl = document.createElement("span");
        exprEl.className = "conv-expr";
        exprEl.textContent = turn.expression;
        aTags.appendChild(exprEl);
      }

      // Response source badge: DETERMINISTIC | LOCAL AI | FALLBACK
      const respSrcRaw = String(turn.response_source || "DETERMINISTIC").toUpperCase();
      const respEl = document.createElement("span");
      if (respSrcRaw === "LOCAL_AI") {
        respEl.className = "conv-resp-badge conv-resp-ai";
        respEl.textContent = "LOCAL AI";
        respEl.title = `Generated by ${turn.provider || "local LLM"}`;
      } else if (respSrcRaw === "FALLBACK") {
        respEl.className = "conv-resp-badge conv-resp-fb";
        respEl.textContent = "FALLBACK";
        respEl.title = turn.policy_block_reason
          ? `Policy fallback (${turn.policy_block_reason})`
          : "Deterministic fallback reply";
      } else {
        respEl.className = "conv-resp-badge conv-resp-det";
        respEl.textContent = "DETERMINISTIC";
        respEl.title = "Authoritative deterministic VEX reply";
      }
      aTags.appendChild(respEl);

      // Active profile tag for the turn
      const turnProf = String(turn.interaction_profile || "UNKNOWN").toUpperCase();
      const profEl = document.createElement("span");
      profEl.className = turnProf === "BOSS" ? "conv-prof-badge conv-prof-boss" : "conv-prof-badge";
      profEl.textContent = formatProfileLabel(turnProf);
      aTags.appendChild(profEl);

      const aText = document.createElement("span");
      aText.className = "conv-a-text";
      aText.textContent = turn.display_text || "";
      aBody.append(aTags, aText);
      aRow.append(aRole, aBody);

      // Metadata & Honest Delivery Badges row
      const metaRow = document.createElement("div");
      metaRow.className = "conv-meta-row";
      const leftMeta = document.createElement("span");
      leftMeta.textContent = `${turn.timestamp || "--:--:--"} · #${turn.seq || "?"}`;
      leftMeta.title = `Turn ID: ${turn.turn_id || "unknown"}`;

      const badges = document.createElement("div");
      badges.className = "conv-badges";

      const fpInfo = formatFaceplateBadge(turn.faceplate_ack);
      const fpEl = document.createElement("span");
      fpEl.className = `conv-badge conv-badge-${fpInfo.variant}`;
      fpEl.textContent = fpInfo.label;
      fpEl.title = fpInfo.title;
      badges.appendChild(fpEl);

      const spInfo = formatSpeechBadge(turn.speech);
      const spEl = document.createElement("span");
      spEl.className = `conv-badge conv-badge-${spInfo.variant}`;
      spEl.textContent = spInfo.label;
      spEl.title = spInfo.title;
      badges.appendChild(spEl);

      metaRow.append(leftMeta, badges);
      card.append(qRow, aRow, metaRow);
      frag.appendChild(card);
    });

    dom.convHistory.innerHTML = "";
    dom.convHistory.appendChild(frag);
    dom.convHistory.scrollTop = dom.convHistory.scrollHeight;
  }

  function getEventId(evt) {
    if (evt && evt.id !== undefined && evt.id !== null && String(evt.id).trim() !== "") {
      return String(evt.id);
    }
    return `anon:${evt?.ts_ns || 0}:${evt?.timestamp || ""}:${evt?.subsystem || ""}:${evt?.message || ""}`;
  }

  function createLogRow(evt, id) {
    const row = document.createElement("div");
    row.className = `log-entry log-${evt.level || "INFO"}`;
    row.dataset.eventId = id;

    const ts = document.createElement("span");
    ts.className = "log-ts";
    ts.textContent = evt.timestamp || "--:--:--";

    const lvl = document.createElement("span");
    lvl.className = "log-lvl";
    lvl.textContent = evt.level || "INFO";

    const sub = document.createElement("span");
    sub.className = "log-sub";
    sub.textContent = evt.subsystem || "SYS";

    const msg = document.createElement("span");
    msg.className = "log-msg";
    msg.textContent = evt.message || "";

    row.append(ts, lvl, sub, msg);
    return row;
  }

  function sameEventIds(a, b) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (a[i] !== b[i]) return false;
    }
    return true;
  }

  function findRollingOverlap(prevIds, nextIds) {
    if (prevIds.length === 0 || nextIds.length === 0) return null;
    const firstNext = nextIds[0];
    const dropCount = prevIds.indexOf(firstNext);
    if (dropCount === -1) return null;
    const keepCount = prevIds.length - dropCount;
    if (keepCount > nextIds.length) return null;
    for (let i = 0; i < keepCount; i += 1) {
      if (prevIds[dropCount + i] !== nextIds[i]) return null;
    }
    return { dropCount, appendStart: keepCount };
  }

  function renderEvents(events) {
    if (!Array.isArray(events)) return;

    // Deduplicate by stable ID while preserving server chronological order,
    // and enforce rolling capacity of latest MAX_LOG_EVENTS (100) entries.
    const seen = new Set();
    const deduped = [];
    for (let i = 0; i < events.length; i += 1) {
      const evt = events[i];
      if (!evt || typeof evt !== "object") continue;
      const id = getEventId(evt);
      if (seen.has(id)) continue;
      seen.add(id);
      deduped.push({ evt, id });
    }
    const capped = deduped.slice(-MAX_LOG_EVENTS);
    const nextIds = capped.map((item) => item.id);

    dom.logCount.textContent = `${capped.length} EVT`;

    // Detect any change across the entire ordered ID list (works even when buffer is full)
    if (sameEventIds(state.renderedEventIds, nextIds)) return;

    // Capture manual scroll anchor when AUTO is disabled so reading position never jumps
    let savedScrollTop = 0;
    let anchorId = null;
    let anchorOffset = 0;
    if (!state.autoScroll && dom.eventLog.children.length > 0) {
      savedScrollTop = dom.eventLog.scrollTop;
      const children = dom.eventLog.children;
      for (let i = 0; i < children.length; i += 1) {
        const child = children[i];
        if (child.offsetTop + child.offsetHeight >= savedScrollTop) {
          anchorId = child.dataset.eventId || null;
          anchorOffset = child.offsetTop - savedScrollTop;
          break;
        }
      }
    }

    const overlap = findRollingOverlap(state.renderedEventIds, nextIds);
    if (overlap !== null && dom.eventLog.children.length === state.renderedEventIds.length) {
      // Fast incremental path: trim oldest dropped rows and append only new rows
      for (let i = 0; i < overlap.dropCount; i += 1) {
        if (dom.eventLog.firstElementChild) {
          dom.eventLog.removeChild(dom.eventLog.firstElementChild);
        }
      }
      if (overlap.appendStart < capped.length) {
        const frag = document.createDocumentFragment();
        for (let i = overlap.appendStart; i < capped.length; i += 1) {
          frag.appendChild(createLogRow(capped[i].evt, capped[i].id));
        }
        dom.eventLog.appendChild(frag);
      }
    } else {
      // Full rebuild path (initial load, mode switch, or interleaved timestamp)
      const frag = document.createDocumentFragment();
      for (let i = 0; i < capped.length; i += 1) {
        frag.appendChild(createLogRow(capped[i].evt, capped[i].id));
      }
      dom.eventLog.innerHTML = "";
      dom.eventLog.appendChild(frag);
    }

    state.renderedEventIds = nextIds;

    if (state.autoScroll) {
      dom.eventLog.scrollTop = dom.eventLog.scrollHeight;
    } else if (anchorId) {
      let anchorEl = null;
      const children = dom.eventLog.children;
      for (let i = 0; i < children.length; i += 1) {
        if (children[i].dataset.eventId === anchorId) {
          anchorEl = children[i];
          break;
        }
      }
      if (anchorEl) {
        dom.eventLog.scrollTop = Math.max(0, anchorEl.offsetTop - anchorOffset);
      } else {
        dom.eventLog.scrollTop = savedScrollTop;
      }
    } else {
      dom.eventLog.scrollTop = savedScrollTop;
    }
  }

  /* ---------- Low-CPU Oscilloscope Canvas ---------- */
  function isScopeVisible() {
    if (document.hidden) return false;
    const isTouch =
      dom.body.classList.contains("touch-480") ||
      dom.body.classList.contains("touch-480-preview");
    if (isTouch && dom.body.dataset.activeTab !== "core") return false;
    return Boolean(dom.canvas && dom.canvas.width > 0 && dom.canvas.height > 0);
  }

  function resizeCanvas() {
    const canvas = dom.canvas;
    if (!canvas || !canvas.parentElement) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.floor(rect.width * dpr);
    canvas.height = Math.floor(rect.height * dpr);
  }

  function drawTelemetryScope() {
    if (!isScopeVisible()) return;
    const canvas = dom.canvas;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;

    ctx.clearRect(0, 0, w, h);

    ctx.strokeStyle = "rgba(54, 69, 84, 0.32)";
    ctx.lineWidth = 1;
    for (let r = 1; r < 4; r += 1) {
      const y = Math.round((h / 4) * r) + 0.5;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    for (let c = 1; c < 8; c += 1) {
      const x = Math.round((w / 8) * c) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }

    // Gentle 4 FPS sweep bar (low CPU load on Raspberry Pi 5)
    state.sweepPhase = (state.sweepPhase + 0.035) % 1;
    const sweepX = state.sweepPhase * w;
    const sweepGrad = ctx.createLinearGradient(sweepX - 42, 0, sweepX, 0);
    sweepGrad.addColorStop(0, "rgba(229, 37, 43, 0)");
    sweepGrad.addColorStop(1, "rgba(229, 37, 43, 0.14)");
    ctx.fillStyle = sweepGrad;
    ctx.fillRect(Math.max(0, sweepX - 42), 0, 42, h);

    if (!state.latest) return;

    const cpuHist = (state.latest.system.cpu.history || []).filter((v) => typeof v === "number");
    const tempHist = (state.latest.system.temperature.history || []).filter((v) => typeof v === "number");

    drawTrace(ctx, cpuHist, 0, 100, "#ff4248", "rgba(229, 37, 43, 0.16)", w, h);
    drawTrace(ctx, tempHist, 25, 95, "#22e66b", "rgba(34, 230, 107, 0.09)", w, h);
  }

  function drawTrace(ctx, values, minVal, maxVal, strokeColor, fillColor, w, h) {
    if (values.length === 0) return;
    const padY = 8;
    const usableH = h - padY * 2;

    if (values.length === 1) {
      const norm = Math.max(0, Math.min(1, (values[0] - minVal) / (maxVal - minVal)));
      const y = h - padY - norm * usableH;
      ctx.beginPath();
      ctx.arc(w - 8, y, Math.max(3, w / 150), 0, Math.PI * 2);
      ctx.fillStyle = strokeColor;
      ctx.fill();
      return;
    }

    const stepX = w / (values.length - 1);
    const points = values.map((v, i) => {
      const norm = Math.max(0, Math.min(1, (v - minVal) / (maxVal - minVal)));
      return { x: i * stepX, y: h - padY - norm * usableH };
    });

    ctx.beginPath();
    ctx.moveTo(points[0].x, h);
    points.forEach((p) => ctx.lineTo(p.x, p.y));
    ctx.lineTo(points[points.length - 1].x, h);
    ctx.closePath();
    ctx.fillStyle = fillColor;
    ctx.fill();

    ctx.beginPath();
    points.forEach((p, i) => {
      if (i === 0) ctx.moveTo(p.x, p.y);
      else ctx.lineTo(p.x, p.y);
    });
    ctx.strokeStyle = strokeColor;
    ctx.lineWidth = Math.max(1.6, w / 280);
    ctx.stroke();

    const last = points[points.length - 1];
    ctx.beginPath();
    ctx.arc(last.x - 2, last.y, Math.max(2.6, w / 160), 0, Math.PI * 2);
    ctx.fillStyle = strokeColor;
    ctx.fill();
  }

  /* ---------- API Communication & Command Acknowledgment Tracking ---------- */
  async function fetchTelemetry() {
    if (state.isFetching || document.hidden) return;
    state.isFetching = true;
    try {
      const res = await fetch("/api/telemetry", { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setLed(dom.hdrLinkLed, "green", true);
      dom.hdrLinkText.textContent = "LINK OK";
      render(data);
    } catch (_err) {
      setLed(dom.hdrLinkLed, "red", true);
      dom.hdrLinkText.textContent = "OFFLINE";
    } finally {
      state.isFetching = false;
    }
  }

  function pollPendingAck(commandId, attemptsLeft = 6) {
    if (state.pendingAckTimer) {
      window.clearTimeout(state.pendingAckTimer);
      state.pendingAckTimer = null;
    }
    if (!commandId || attemptsLeft <= 0) return;

    state.pendingAckTimer = window.setTimeout(async () => {
      try {
        const res = await fetch(`/api/commands/${encodeURIComponent(commandId)}`, {
          cache: "no-store",
        });
        if (res.ok) {
          const ack = await res.json();
          showAck(ack.status, ack.detail || "", commandId);
          fetchTelemetry();
          return;
        }
      } catch (_err) {
        // Retry briefly until timeout
      }
      pollPendingAck(commandId, attemptsLeft - 1);
    }, 350);
  }

  async function postAction(endpoint, body = {}) {
    showAck("QUEUED", "Waiting for execution acknowledgment...");
    try {
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));

      if (!res.ok) {
        showAck(data.status || `HTTP_${res.status}`, data.error || data.detail || "Command rejected");
        return;
      }

      if (data.command_ack) {
        const ack = data.command_ack;
        showAck(ack.status, ack.detail || "", ack.command_id || "");
        if (ack.status === "QUEUED" && ack.command_id) {
          pollPendingAck(ack.command_id);
        }
      } else {
        showAck("EXECUTED", "Mode updated");
      }

      if (data.system) {
        render(data);
      }
    } catch (_err) {
      showAck("ERROR", "Network request failed");
    }
  }

  function pollSpeechRequest(requestId, attemptsLeft = 16) {
    if (state.pendingSpeechTimer) {
      window.clearTimeout(state.pendingSpeechTimer);
      state.pendingSpeechTimer = null;
    }
    if (!requestId || attemptsLeft <= 0) {
      fetchTelemetry();
      return;
    }

    state.pendingSpeechTimer = window.setTimeout(async () => {
      state.pendingSpeechTimer = null;
      try {
        const res = await fetch(`/api/vocalizer/requests/${encodeURIComponent(requestId)}`, {
          cache: "no-store",
        });
        if (res.ok) {
          const rec = await res.json();
          const st = String(rec.status || "").toUpperCase();
          if (st !== "QUEUED" && st !== "DISPATCHING") {
            const info = formatSpeechBadge(rec);
            const led = info.variant === "ok" ? "green" : (info.variant === "err" ? "red" : "amber");
            setConvProgress(led, `SPEECH: ${info.label} — ${info.title}`);
            fetchTelemetry();
            return;
          }
        }
      } catch (_err) {
        // Bounded retry until timeout
      }
      pollSpeechRequest(requestId, attemptsLeft - 1);
    }, 350);
  }

  async function submitQuestion() {
    if (!dom.convInput || state.isAsking) return;
    const raw = dom.convInput.value.trim();
    if (!raw) {
      setConvProgress("amber", "Enter a question for Vex first");
      return;
    }

    const vocEnabled = Boolean(state.latest?.vocalizer?.enabled);
    const speakRequested = Boolean(vocEnabled && state.speakEnabled);

    state.isAsking = true;
    dom.btnConvSend.disabled = true;
    setConvProgress("amber", "ASKING VEX...", true);

    try {
      const res = await fetch("/api/conversation/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question: raw,
          speak: speakRequested,
          source: "console_text",
        }),
      });
      const data = await res.json().catch(() => ({}));

      if (!res.ok) {
        setConvProgress("red", data.error || `Request rejected (HTTP ${res.status})`);
        return;
      }

      dom.convInput.value = "";
      if (data.snapshot && data.snapshot.system) {
        render(data.snapshot);
      }

      const fpAck = data.faceplate_ack || {};
      if (fpAck.status === "QUEUED" && fpAck.command_id) {
        pollPendingAck(fpAck.command_id);
      }

      const speech = data.speech || {};
      const spInfo = formatSpeechBadge(speech);
      if ((speech.status === "QUEUED" || speech.status === "DISPATCHING") && speech.request_id) {
        setConvProgress("amber", `REPLY READY — Speech ${spInfo.label.toLowerCase()}...`, true);
        pollSpeechRequest(speech.request_id);
      } else {
        const led = spInfo.variant === "ok" ? "green" : (spInfo.variant === "err" ? "red" : "amber");
        const fpInfo = formatFaceplateBadge(fpAck);
        setConvProgress(led, `REPLY READY — ${fpInfo.label} · ${spInfo.label}`);
      }
    } catch (_err) {
      setConvProgress("red", "Network error while contacting console backend");
    } finally {
      state.isAsking = false;
      dom.btnConvSend.disabled = false;
      dom.convInput.focus();
    }
  }

  /* ---------- Event Wiring ---------- */
  function bindControls() {
    if (dom.convForm) {
      dom.convForm.addEventListener("submit", (evt) => {
        evt.preventDefault();
        submitQuestion();
      });
    }

    if (dom.btnConvSpeak) {
      dom.btnConvSpeak.addEventListener("click", () => {
        if (dom.btnConvSpeak.disabled) return;
        state.speakUserTouched = true;
        state.speakEnabled = !state.speakEnabled;
        const voc = state.latest?.vocalizer || { enabled: false };
        const sleep = state.latest?.sleep || {};
        const isLive = state.latest?.meta?.telemetry_mode === "live";
        renderVocalizerStatus(voc, sleep, isLive);
      });
    }

    // Family-safe profile selector (clears session conversation memory)
    if (dom.profileSelect) {
      dom.profileSelect.addEventListener("change", async () => {
        const chosen = dom.profileSelect.value;
        try {
          const res = await fetch("/api/profile", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ profile: chosen }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            setConvProgress("red", data.error || `Profile change rejected (HTTP ${res.status})`);
            return;
          }
          if (data.system) render(data);
          setConvProgress("green", `Profile set to ${formatProfileLabel(chosen)} (session memory cleared)`);
        } catch (_err) {
          setConvProgress("red", "Failed to update interaction profile");
        }
      });
    }

    // Localhost-only temporary Boss Mode lease controls (credential never stored or logged)
    if (dom.btnBossOpen && dom.bossAuthBar) {
      dom.btnBossOpen.addEventListener("click", () => {
        dom.bossAuthBar.hidden = !dom.bossAuthBar.hidden;
        if (!dom.bossAuthBar.hidden && dom.bossTokenInput) {
          dom.bossTokenInput.value = "";
          dom.bossTokenInput.focus();
        }
      });
    }

    if (dom.btnBossCancel && dom.bossAuthBar) {
      dom.btnBossCancel.addEventListener("click", () => {
        if (dom.bossTokenInput) dom.bossTokenInput.value = "";
        dom.bossAuthBar.hidden = true;
      });
    }

    if (dom.bossAuthBar) {
      dom.bossAuthBar.addEventListener("submit", async (evt) => {
        evt.preventDefault();
        const rawCred = dom.bossTokenInput ? dom.bossTokenInput.value : "";
        const mins = dom.bossDurationSelect ? Number(dom.bossDurationSelect.value) : 15;
        if (dom.bossTokenInput) dom.bossTokenInput.value = "";
        if (!rawCred.trim()) {
          setConvProgress("amber", "Enter dedicated owner credential to unlock Boss Mode");
          return;
        }
        try {
          const res = await fetch("/api/profile/boss/activate", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ owner_token: rawCred, duration_minutes: mins }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            setConvProgress("red", data.error || `Boss Mode authorization failed (HTTP ${res.status})`);
            return;
          }
          dom.bossAuthBar.hidden = true;
          if (data.system) render(data);
          setConvProgress("amber", `BOSS MODE active for this console session (${mins}m temporary lease)`);
        } catch (_err) {
          setConvProgress("red", "Network error during owner authentication");
        }
      });
    }

    if (dom.btnBossRevoke) {
      dom.btnBossRevoke.addEventListener("click", async () => {
        try {
          const res = await fetch("/api/profile/boss/revoke", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            setConvProgress("red", data.error || `Revoke failed (HTTP ${res.status})`);
            return;
          }
          if (data.system) render(data);
          setConvProgress("green", "Boss Mode revoked — reverted to UNKNOWN and cleared Boss memory");
        } catch (_err) {
          setConvProgress("red", "Failed to revoke Boss Mode lease");
        }
      });
    }
    dom.btnTelemetrySim.addEventListener("click", () => {
      postAction("/api/mode", { mode: "simulated" });
    });

    dom.btnTelemetryLive.addEventListener("click", () => {
      postAction("/api/mode", { mode: "live" });
    });

    dom.btnPingVex.addEventListener("click", () => {
      postAction("/api/command", { action: "ping", payload: {} });
    });

    dom.btnWakeVex.addEventListener("click", () => {
      postAction("/api/command", { action: "wake", payload: {} });
    });

    dom.btnModeAuto.addEventListener("click", () => {
      postAction("/api/command", { action: "set_control_mode", payload: { mode: "AUTONOMOUS" } });
    });

    dom.btnModeManual.addEventListener("click", () => {
      postAction("/api/command", { action: "set_control_mode", payload: { mode: "MANUAL" } });
    });

    dom.btnToggleBolt.addEventListener("click", () => {
      postAction("/api/command", { action: "toggle_bolt", payload: { engaged: null } });
    });

    dom.btnSimMotion.addEventListener("click", () => {
      postAction("/api/sim/motion");
    });

    dom.btnSarcasmDown.addEventListener("click", () => {
      postAction("/api/command", { action: "set_sarcasm", payload: { delta: -10 } });
    });

    dom.btnSarcasmUp.addEventListener("click", () => {
      postAction("/api/command", { action: "set_sarcasm", payload: { delta: 10 } });
    });

    dom.btnAutoScroll.addEventListener("click", () => {
      state.autoScroll = !state.autoScroll;
      dom.btnAutoScroll.classList.toggle("btn-tiny-active", state.autoScroll);
      dom.btnAutoScroll.textContent = state.autoScroll ? "AUTO" : "PAUSED";
      if (state.autoScroll) {
        dom.eventLog.scrollTop = dom.eventLog.scrollHeight;
      }
    });

    dom.touchTabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        const target = tab.dataset.tab;
        dom.body.dataset.activeTab = target;
        dom.touchTabs.forEach((btn) => btn.classList.toggle("is-active", btn === tab));
        if (target === "core") {
          window.requestAnimationFrame(() => {
            resizeCanvas();
            drawTelemetryScope();
          });
        } else if (target === "chat" && dom.convHistory) {
          dom.convHistory.scrollTop = dom.convHistory.scrollHeight;
        } else if (target === "log" && state.autoScroll) {
          dom.eventLog.scrollTop = dom.eventLog.scrollHeight;
        }
      });
    });

    if (dom.btnTouchPreview) {
      dom.btnTouchPreview.addEventListener("click", () => setPreviewMode(true));
    }
    if (dom.btnExitPreview) {
      dom.btnExitPreview.addEventListener("click", () => setPreviewMode(false));
    }

    window.addEventListener("resize", () => {
      detectTouchscreenViewport();
      resizeCanvas();
      drawTelemetryScope();
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        fetchTelemetry();
      }
    });
  }

  /* ---------- Bootstrap ---------- */
  function init() {
    initSarcasmMeter();
    detectTouchscreenViewport();

    const params = new URLSearchParams(window.location.search);
    if (params.get("mode") === "touch") {
      setPreviewMode(true);
    }

    bindControls();
    resizeCanvas();
    fetchTelemetry();
    window.setInterval(fetchTelemetry, POLL_MS);
    window.setInterval(drawTelemetryScope, SCOPE_FPS_MS);
  }

  init();
})();
