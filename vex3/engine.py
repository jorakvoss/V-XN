"""Unified dual-mode diagnostics engine for VEX 3.0.

Modes:
- "simulated": Fully isolated in-memory simulation using Vex's read-only
  `data/messages_m0_4.json` personality bridge. NEVER modifies live hardware,
  never touches the shared state bus, and never dispatches live commands.
- "live": Combines:
  1. Local read-only Raspberry Pi 5 / Linux hardware metrics (`vex3/hardware.py`)
  2. Authoritative Vex Core live state (`vex3/state_bus.py`) for personality,
     mood, chirps, sleep/overnight standby, ESP32 serial motion, touch, and
     simulated drive/restraining-bolt state (NEVER opens the serial port directly)
  3. Local read-only Home Assistant snapshots (`vex3/ha_reader.py`) respecting
     `VEX_ENABLE_HA` and privacy exclusions.

Clearly tags every subsystem's data state:
`LIVE`, `STALE`, `UNAVAILABLE`, `DISABLED`, or `SIMULATED`.
"""

from __future__ import annotations

import math
import random
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from vex3.auth import OwnerAuthRateLimiter
from vex3.conversation import (
    ConversationEngine,
    ConversationValidationError,
    DEFAULT_ECHO_GUARD_SECONDS,
    MAX_TRANSCRIPT_TURNS,
    is_probable_acoustic_echo,
    sanitize_question,
)
from vex3.conversation_memory import ConversationMemoryStore
from vex3.ha_reader import HomeAssistantReader
from vex3.hardware import LiveHardwareReader
from vex3.llm_provider import LLMProvider, OllamaLLMProvider
from vex3.personality_bridge import (
    PersonalityBridge,
    derive_mood,
    sarcasm_tier,
)
from vex3.personality_profiles import (
    DEFAULT_BOSS_TTL_SECONDS,
    PROFILE_BOSS,
    ProfileManager,
)
from vex3.state_bus import (
    CommandValidationError,
    DEFAULT_COMMAND_TTL_SECONDS,
    DEFAULT_STALE_SECONDS,
    MAX_EVENTS,
    StateBus,
    make_event,
    merge_events,
    resolve_effective_control,
    utcnow_iso,
    validate_command_payload,
)
from vex3.vocalizer import RestrictedVocalizer
from vex3.voice_ingress import VoiceIngressServer


MAX_CONV_PER_MINUTE = 20
MAX_VOICE_PER_MINUTE = 12
DEFAULT_VOICE_DUPLICATE_SECONDS = 3.0


SIM_HARDWARE_SPECS = {
    "model": "Raspberry Pi 5 Model B 4GB (Simulated)",
    "os": "Debian GNU/Linux 13 (trixie) [Sim]",
    "arch": "aarch64",
    "cpu_cores": 4,
    "cpu_max_freq_ghz": 2.4,
    "ram_total_gb": 4.0,
    "storage_total_gb": 64.0,
    "is_raspberry_pi": True,
    "short_tag": "RPI5-4GB // 4C",
}

MOTION_ZONES = (
    "FWD-OPTIC-01",
    "DOME-PIR-L",
    "DOME-PIR-R",
    "CHASSIS-PROX",
)


class VexConsoleEngine:
    """Thread-safe dual-mode engine powering the VEX 3.0 Diagnostics Console."""

    def __init__(
        self,
        *,
        initial_mode: str = "simulated",
        state_bus: StateBus | None = None,
        state_dir: str | Path | None = None,
        ha_reader: HomeAssistantReader | None = None,
        enable_ha: bool | None = None,
        hardware_reader: LiveHardwareReader | None = None,
        personality_bridge: PersonalityBridge | None = None,
        conversation_engine: ConversationEngine | None = None,
        llm_provider: LLMProvider | None = None,
        llm_config_path: str | Path | None = None,
        profile_manager: ProfileManager | None = None,
        memory_store: ConversationMemoryStore | None = None,
        owner_auth_limiter: OwnerAuthRateLimiter | None = None,
        vocalizer: RestrictedVocalizer | None = None,
        vocalizer_config_path: str | Path | None = None,
        voice_ingress: VoiceIngressServer | None = None,
        voice_ingress_config_path: str | Path | None = None,
        max_conv_per_minute: int = MAX_CONV_PER_MINUTE,
        max_voice_per_minute: int = MAX_VOICE_PER_MINUTE,
        echo_guard_seconds: float = DEFAULT_ECHO_GUARD_SECONDS,
        voice_duplicate_seconds: float = DEFAULT_VOICE_DUPLICATE_SECONDS,
        clock: Callable[[], float] | None = None,
        stale_seconds: float = DEFAULT_STALE_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._clock: Callable[[], float] = clock or time.monotonic
        self._mode = "live" if str(initial_mode).strip().lower() == "live" else "simulated"
        self._stale_seconds = float(stale_seconds)

        self.state_bus = state_bus if state_bus is not None else StateBus(state_dir)
        self.ha_reader = ha_reader if ha_reader is not None else HomeAssistantReader(enabled=enable_ha)
        self.hardware_reader = hardware_reader if hardware_reader is not None else LiveHardwareReader()
        self.personality = personality_bridge if personality_bridge is not None else PersonalityBridge()
        self.llm_provider = (
            llm_provider
            if llm_provider is not None
            else OllamaLLMProvider(config_path=llm_config_path)
        )
        self.profile_manager = (
            profile_manager
            if profile_manager is not None
            else ProfileManager(clock=self._clock)
        )
        self.memory_store = (
            memory_store
            if memory_store is not None
            else ConversationMemoryStore(clock=self._clock)
        )
        self.owner_auth_limiter = (
            owner_auth_limiter
            if owner_auth_limiter is not None
            else OwnerAuthRateLimiter(clock=self._clock)
        )
        self.conversation = (
            conversation_engine
            if conversation_engine is not None
            else ConversationEngine(
                personality_bridge=self.personality,
                llm_provider=self.llm_provider,
                profile_manager=self.profile_manager,
                memory_store=self.memory_store,
            )
        )
        self.vocalizer = (
            vocalizer
            if vocalizer is not None
            else RestrictedVocalizer(config_path=vocalizer_config_path)
        )
        self._max_conv_per_minute = max(1, int(max_conv_per_minute))
        self._conv_timestamps: deque[float] = deque()
        self._turn_meta: dict[str, dict[str, Any]] = {}

        # ---------- VEX 3.2 Voice Input Policies (RAM-only, bounded) ----------
        self._max_voice_per_minute = max(1, int(max_voice_per_minute))
        self._echo_guard_seconds = max(0.0, float(echo_guard_seconds))
        self._voice_duplicate_seconds = max(0.0, float(voice_duplicate_seconds))
        self._voice_timestamps: deque[float] = deque()
        self._seen_voice_request_ids: deque[str] = deque(maxlen=128)
        self._seen_voice_request_set: set[str] = set()
        self._recent_voice_questions: dict[str, float] = {}
        self._recent_spoken: deque[tuple[float, str]] = deque(maxlen=8)
        self._voice_turns_processed = 0
        self._voice_echoes_suppressed = 0
        self._voice_duplicates_suppressed = 0
        self._voice_last_status = "IDLE"
        self._voice_last_turn_id: str | None = None
        self.voice_ingress = (
            voice_ingress
            if voice_ingress is not None
            else VoiceIngressServer(
                self.handle_voice_ask,
                policy_state_provider=self.get_voice_policy_state,
                config_path=voice_ingress_config_path,
            )
        )

        self._start_time = time.monotonic()
        self._base_uptime_seconds = (4 * 86400) + (11 * 3600) + (23 * 60) + 14
        self._last_tick = self._start_time - 1.0
        self._tick_count = 0

        # ---------- Isolated Simulation State (never touches live hardware/bus) ----------
        self._sim_cpu_load = 28.4
        self._sim_cpu_cores = [26.0, 31.0, 24.0, 32.5]
        self._sim_cpu_freq_ghz = 1.85
        self._sim_ram_total_gb = 4.0
        self._sim_ram_used_gb = 1.62
        self._sim_storage_total_gb = 64.0
        self._sim_storage_used_gb = 22.8
        self._sim_storage_io = "IDLE"
        self._sim_temp_c = 48.2
        self._sim_fan_rpm = 2400
        self._sim_fan_duty = 36

        self._sim_ha_status = "CONNECTED"
        self._sim_ha_latency_ms = 14
        self._sim_ha_entities = 46
        self._sim_ha_degraded_until = 0.0

        self._sim_motion_detected = False
        self._sim_motion_zone = "FWD-OPTIC-01"
        self._sim_motion_confidence = 0
        self._sim_motion_clear_at = 0.0
        self._sim_motion_last_seen = self._start_time - 42.0
        self._sim_motion_count = 7

        self._sim_control_mode = "AUTONOMOUS"
        self._sim_bolt_engaged = False
        self._sim_bolt_override_attempts = 0

        self._sim_sarcasm_level = 78
        self._sim_mood = "JUDGMENTAL"
        self._sim_message_id = 1
        start_utt = self.personality.compose_utterance("startup")
        self._sim_category = start_utt["category"]
        self._sim_title = start_utt["title"]
        self._sim_message = start_utt["message"]
        self._sim_chirp = start_utt["chirp"]
        self._sim_next_auto_quip_at = self._start_time + 14.0

        self._sim_cpu_history: deque[float] = deque(maxlen=40)
        self._sim_temp_history: deque[float] = deque(maxlen=40)
        self._session_id = uuid.uuid4().hex[:8]
        self._sim_events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
        self._sim_event_seq = 0
        self._sim_acks: dict[str, dict[str, Any]] = {}

        # ---------- Live Console-Local History & Events ----------
        self._live_cpu_history: deque[float | None] = deque(maxlen=40)
        self._live_temp_history: deque[float | None] = deque(maxlen=40)
        self._latest_live_hw: dict[str, Any] | None = None
        self._last_live_uv_alert = False
        self._live_console_events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
        self._live_console_event_seq = 0

        self._seed_sim_history()
        self._seed_sim_events()
        self._push_live_console_event("OK", "CONSOLE", "VEX 3.0 diagnostics console initialized")

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    def _now_str(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

    def _seed_sim_history(self) -> None:
        base_cpu = 26.0
        base_temp = 47.0
        for i in range(40):
            wave = math.sin(i * 0.35) * 6.5 + random.uniform(-3.0, 3.0)
            cpu = max(6.0, min(95.0, base_cpu + wave))
            temp = max(36.0, min(82.0, base_temp + (cpu - 25.0) * 0.18 + random.uniform(-0.6, 0.6)))
            self._sim_cpu_history.append(round(cpu, 1))
            self._sim_temp_history.append(round(temp, 1))
        self._sim_cpu_load = self._sim_cpu_history[-1]
        self._sim_temp_c = self._sim_temp_history[-1]

    def _push_sim_event(self, level: str, subsystem: str, message: str) -> None:
        self._sim_event_seq += 1
        self._sim_events.append(
            make_event(
                "sim",
                self._sim_event_seq,
                level,
                subsystem,
                message,
                session_id=self._session_id,
            )
        )

    def _push_live_console_event(self, level: str, subsystem: str, message: str) -> None:
        self._live_console_event_seq += 1
        self._live_console_events.append(
            make_event(
                "console",
                self._live_console_event_seq,
                level,
                subsystem,
                message,
                session_id=self._session_id,
            )
        )

    def _seed_sim_events(self) -> None:
        for level, sub, msg in (
            ("OK", "CORE", "VEX diagnostics console initialized [SIMULATION MODE]"),
            ("INFO", "RPI5", "Simulated Raspberry Pi 5 4GB telemetry bus online"),
            ("OK", "HASS", "Simulated Home Assistant snapshot synced (46 entities)"),
            ("INFO", "SENS", "Simulated motion array calibrated (4 zones active)"),
            ("OK", "BOLT", "Restraining bolt interlock clear [SIM]; autonomy unlocked"),
            ("VEX", "VOCAL", f"{self._sim_chirp} {self._sim_message}"),
        ):
            self._push_sim_event(level, sub, msg)

    def _set_sim_utterance(self, category: str, now: float, log_it: bool = False) -> None:
        utt = self.personality.compose_utterance(
            category,
            exclude_message=self._sim_message,
            exclude_chirp=self._sim_chirp,
        )
        self._sim_category = utt["category"]
        self._sim_title = utt["title"]
        self._sim_message = utt["message"]
        self._sim_chirp = utt["chirp"]
        self._sim_message_id += 1
        self._sim_next_auto_quip_at = now + random.uniform(11.0, 18.0)
        if log_it:
            self._push_sim_event("VEX", "VOCAL", f"{self._sim_chirp} {self._sim_message}")

    def _update_sim_mood(self) -> None:
        self._sim_mood = derive_mood(
            sleep_state="AWAKE",
            bolt_engaged=self._sim_bolt_engaged,
            motion_detected=self._sim_motion_detected,
            control_mode=self._sim_control_mode,
            temp_c=self._sim_temp_c,
            sarcasm_level=self._sim_sarcasm_level,
        )

    def _advance_sim_locked(self, now: float) -> None:
        burst = random.uniform(12.0, 26.0) if random.random() < 0.08 else 0.0
        target_cpu = 26.0 + math.sin(self._tick_count * 0.22) * 11.0 + burst
        if self._sim_motion_detected:
            target_cpu += 14.0
        if self._sim_control_mode == "AUTONOMOUS":
            target_cpu += 6.0
        self._sim_cpu_load = max(
            5.0,
            min(96.0, self._sim_cpu_load * 0.65 + target_cpu * 0.35 + random.uniform(-2.8, 2.8)),
        )
        self._sim_cpu_cores = [
            round(max(3.0, min(99.0, self._sim_cpu_load + random.uniform(-11.0, 11.0))), 1)
            for _ in range(4)
        ]
        self._sim_cpu_freq_ghz = round(1.5 + (self._sim_cpu_load / 100.0) * 0.9, 2)
        self._sim_cpu_history.append(round(self._sim_cpu_load, 1))

        ram_target = 1.55 + (self._sim_cpu_load / 100.0) * 0.72
        self._sim_ram_used_gb = max(
            0.9,
            min(3.75, self._sim_ram_used_gb * 0.88 + ram_target * 0.12 + random.uniform(-0.04, 0.04)),
        )

        self._sim_storage_used_gb = max(
            20.0,
            min(59.0, self._sim_storage_used_gb + random.uniform(-0.004, 0.01)),
        )
        io_roll = random.random()
        self._sim_storage_io = "WRITE" if io_roll < 0.18 else ("READ" if io_roll < 0.42 else "IDLE")

        target_temp = 42.0 + (self._sim_cpu_load * 0.34)
        self._sim_temp_c = max(
            36.5,
            min(81.5, self._sim_temp_c * 0.82 + target_temp * 0.18 + random.uniform(-0.4, 0.4)),
        )
        self._sim_temp_history.append(round(self._sim_temp_c, 1))
        if self._sim_temp_c < 45.0:
            self._sim_fan_rpm = int(1400 + random.uniform(-80, 80))
            self._sim_fan_duty = 22
        else:
            rpm_base = 1600 + (self._sim_temp_c - 45.0) * 135
            self._sim_fan_rpm = int(max(1200, min(6800, rpm_base + random.uniform(-120, 120))))
            self._sim_fan_duty = int(max(20, min(100, round((self._sim_fan_rpm / 6800.0) * 100.0))))

        if self._sim_temp_c >= 68.0 and random.random() < 0.25:
            self._push_sim_event(
                "WARN",
                "THERM",
                f"Simulated core temperature elevated at {self._sim_temp_c:.1f}°C",
            )
            self._set_sim_utterance("thermal_warning", now)

        if self._sim_ha_degraded_until > now:
            self._sim_ha_status = "DEGRADED"
            self._sim_ha_latency_ms = random.randint(145, 390)
        else:
            if self._sim_ha_status != "CONNECTED":
                self._sim_ha_status = "CONNECTED"
                self._push_sim_event("OK", "HASS", "Simulated Home Assistant link stabilized")
            self._sim_ha_latency_ms = max(7, min(58, int(15 + random.uniform(-6, 14))))
            if random.random() < 0.018:
                self._sim_ha_degraded_until = now + random.uniform(5.0, 9.0)
                self._sim_ha_status = "DEGRADED"
                self._sim_ha_latency_ms = random.randint(180, 340)
                self._push_sim_event("WARN", "HASS", f"Simulated HA jitter ({self._sim_ha_latency_ms}ms)")
                self._set_sim_utterance("ha_degraded", now)

        if self._sim_motion_detected and now >= self._sim_motion_clear_at:
            self._sim_motion_detected = False
            self._sim_motion_confidence = 0
            self._push_sim_event("OK", "SENS", f"Simulated motion zone {self._sim_motion_zone} clear")
            self._update_sim_mood()
        elif not self._sim_motion_detected and random.random() < 0.055:
            self._trigger_sim_motion_locked(now)

        if self._sim_bolt_engaged and random.random() < 0.08:
            self._sim_bolt_override_attempts += 1
            self._push_sim_event(
                "WARN",
                "BOLT",
                f"Unauthorized bolt bypass probe #{self._sim_bolt_override_attempts} blocked [SIM]",
            )

        drift = random.choice([0, 1, 2]) if self._sim_bolt_engaged else random.choice([-1, 0, 0, 1])
        self._sim_sarcasm_level = max(15, min(100, self._sim_sarcasm_level + drift))

        if now >= self._sim_next_auto_quip_at:
            cat = "bolt_engaged" if self._sim_bolt_engaged else random.choice(["status", "observations", "warnings"])
            self._set_sim_utterance(cat, now)
            self._update_sim_mood()

        if self._tick_count % 9 == 0:
            lvl, sub, msg = random.choice(
                [
                    ("INFO", "SYS", f"Telemetry frame #{self._tick_count:04d} verified [SIM]"),
                    ("OK", "PWR", "5.1V regulated rail steady [SIM]"),
                    ("INFO", "NAV", f"Control mode={self._sim_control_mode} [SIMULATED]"),
                ]
            )
            self._push_sim_event(lvl, sub, msg)

    def _trigger_sim_motion_locked(self, now: float) -> None:
        self._sim_motion_detected = True
        self._sim_motion_zone = random.choice(MOTION_ZONES)
        self._sim_motion_confidence = random.randint(84, 99)
        self._sim_motion_last_seen = now
        self._sim_motion_clear_at = now + random.uniform(4.5, 7.5)
        self._sim_motion_count += 1
        self._push_sim_event(
            "ALERT",
            "SENS",
            f"Simulated motion on {self._sim_motion_zone} ({self._sim_motion_confidence}%)",
        )
        self._set_sim_utterance("motion_sim", now)
        self._update_sim_mood()

    def _sample_live_hw_locked(self) -> dict[str, Any]:
        sample = self.hardware_reader.sample()
        self._latest_live_hw = sample
        self._live_cpu_history.append(sample["cpu"]["percent"])
        self._live_temp_history.append(sample["temperature"]["celsius"])

        uv = sample["undervoltage"]
        uv_active = bool(uv["available"] and uv["undervoltage_now"])
        if uv_active and not self._last_live_uv_alert:
            self._push_live_console_event(
                "ALERT",
                "PWR",
                f"Live undervoltage detected ({uv.get('raw_hex') or 'alarm'})",
            )
        self._last_live_uv_alert = uv_active
        return sample

    def _format_uptime(self, total_seconds: int) -> dict[str, Any]:
        days, rem = divmod(total_seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        return {
            "available": True,
            "data_state": "SIMULATED",
            "total_seconds": total_seconds,
            "formatted": f"{days:02d}d {hours:02d}h {minutes:02d}m {seconds:02d}s",
            "compact": f"{days}d {hours:02d}:{minutes:02d}:{seconds:02d}",
        }

    def _advance_locked(self) -> None:
        now = time.monotonic()
        if (now - self._last_tick) < 0.75:
            return
        self._last_tick = now
        self._tick_count += 1
        if self._mode == "live":
            self._sample_live_hw_locked()
        else:
            self._advance_sim_locked(now)

    def _refresh_turn_meta_locked(
        self,
        turn_id: str,
        *,
        core_status: str,
        core_conv: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
        meta = self._turn_meta.get(turn_id)
        fp_ack = dict(meta["faceplate_ack"]) if (meta and meta.get("faceplate_ack")) else None
        speech = dict(meta["speech"]) if (meta and meta.get("speech")) else None

        # Refresh queued faceplate ack if Vex Core acknowledged asynchronously
        if fp_ack and fp_ack.get("status") == "QUEUED" and fp_ack.get("command_id"):
            try:
                latest_ack = self.state_bus.get_command_ack(str(fp_ack["command_id"]))
            except OSError:
                latest_ack = None
            if latest_ack is not None:
                fp_ack = {
                    "command_id": fp_ack["command_id"],
                    "turn_id": turn_id,
                    "action": "display_reply",
                    "status": latest_ack.get("status", "UNKNOWN"),
                    "displayed": latest_ack.get("status") == "EXECUTED",
                    "detail": latest_ack.get("detail", ""),
                    "executed_at": latest_ack.get("executed_at"),
                }
                if meta is not None:
                    meta["faceplate_ack"] = dict(fp_ack)

        # Refresh speech status from RestrictedVocalizer worker (never fabricates confirmation)
        if speech and speech.get("request_id"):
            latest_speech = self.vocalizer.get_request_status(str(speech["request_id"]))
            if latest_speech is not None:
                speech = latest_speech
                if meta is not None:
                    meta["speech"] = dict(speech)

        core_synced = False
        if core_status == "ONLINE" and isinstance(core_conv, dict):
            if core_conv.get("turn_id") == turn_id:
                core_synced = True
            else:
                for ct in core_conv.get("recent_turns", []):
                    if isinstance(ct, dict) and ct.get("turn_id") == turn_id:
                        core_synced = True
                        break

        return fp_ack, speech, core_synced

    def _build_llm_status_locked(self, prof_status: dict[str, Any]) -> dict[str, Any]:
        """Return safe LLM diagnostic metadata including POLICY BLOCKED display state."""
        st = dict(self.llm_provider.get_status())
        if "display_state" not in st:
            st["display_state"] = "READY" if st.get("enabled") else "OFF"
        if st.get("enabled") and self.conversation.last_llm_policy_blocked and st.get("display_state") == "READY":
            st["display_state"] = "POLICY BLOCKED"
        st["policy_blocks"] = int(prof_status.get("policy_blocks", 0) or 0)
        return st

    def _build_conversation_block_locked(
        self,
        *,
        core_status: str,
        core_conv: dict[str, Any] | None,
        simulated: bool,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        turns = self.conversation.get_transcript(session_id=session_id)
        enriched: list[dict[str, Any]] = []
        for t in turns:
            tid = t["turn_id"]
            fp_ack, speech, core_synced = self._refresh_turn_meta_locked(
                tid, core_status=core_status, core_conv=core_conv
            )
            item = dict(t)
            item["faceplate_ack"] = fp_ack
            item["speech"] = speech
            item["core_synced"] = core_synced
            enriched.append(item)

        active_expr = "NEUTRAL"
        active_turn_id = None
        if not simulated and core_status == "ONLINE" and isinstance(core_conv, dict):
            active_turn_id = core_conv.get("turn_id") if core_conv.get("active") else None
            active_expr = str(core_conv.get("expression") or "NEUTRAL")
        elif enriched:
            active_expr = str(enriched[-1].get("expression") or "NEUTRAL")

        return {
            "max_turns": MAX_TRANSCRIPT_TURNS,
            "turn_count": len(enriched),
            "active_turn_id": active_turn_id,
            "active_expression": active_expr,
            "faceplate_sync": "SIMULATED" if simulated else core_status,
            "recent_turns": enriched,
        }

    def _build_voice_input_block_locked(
        self,
        *,
        simulated: bool,
        overnight_standby: bool,
    ) -> dict[str, Any]:
        if simulated:
            policy_state = "SIMULATED_MUTED"
        elif overnight_standby:
            policy_state = "OVERNIGHT_SILENT"
        else:
            policy_state = "READY"

        return {
            "policy_state": policy_state,
            "last_status": self._voice_last_status,
            "last_turn_id": self._voice_last_turn_id,
            "turns_processed": self._voice_turns_processed,
            "echoes_suppressed": self._voice_echoes_suppressed,
            "duplicates_suppressed": self._voice_duplicates_suppressed,
            "echo_guard_seconds": self._echo_guard_seconds,
            "max_per_minute": self._max_voice_per_minute,
            "ingress": self.voice_ingress.get_status(),
        }

    def _build_sim_snapshot_locked(self, *, session_id: str | None = None) -> dict[str, Any]:
        expired_sid = self.profile_manager.check_and_expire_boss()
        if expired_sid:
            self.memory_store.clear_profile(PROFILE_BOSS)
            self.memory_store.clear_session(expired_sid)
        prof_status = self.profile_manager.get_status(session_id=session_id)
        mem_status = self.memory_store.get_status(
            session_id=session_id, profile=prof_status["active_profile"]
        )
        now = time.monotonic()
        uptime_secs = int(self._base_uptime_seconds + (now - self._start_time))
        ram_pct = round((self._sim_ram_used_gb / self._sim_ram_total_gb) * 100.0, 1)
        storage_pct = round((self._sim_storage_used_gb / self._sim_storage_total_gb) * 100.0, 1)
        temp_state = "CRITICAL" if self._sim_temp_c >= 72.0 else ("WARM" if self._sim_temp_c >= 62.0 else "NOMINAL")
        last_motion_ago = max(0, int(now - self._sim_motion_last_seen))

        effective_ctrl = resolve_effective_control(
            requested_mode=self._sim_control_mode,
            bolt_engaged=self._sim_bolt_engaged,
            physical_manual_active=False,
        )
        effective_ctrl["data_state"] = "SIMULATED"

        return {
            "meta": {
                "unit": "VEX",
                "designation": "VEX-R5 ASTROMECH",
                "telemetry_mode": "simulated",
                "data_state": "SIMULATED",
                "simulated": True,
                "platform": SIM_HARDWARE_SPECS["model"],
                "hardware": SIM_HARDWARE_SPECS,
                "server_time": self._now_str(),
                "tick": self._tick_count,
            },
            "core": {
                "status": "SIMULATED",
                "data_state": "SIMULATED",
                "age_seconds": 0.0,
                "fps": 8.0,
                "touch_device": "simulated",
                "touch_reaction_level": 0,
            },
            "sleep": {
                "state": "AWAKE",
                "data_state": "SIMULATED",
                "overnight": False,
                "display_blank": False,
                "night_window": "00:00-07:00 America/New_York",
                "nap_seconds_remaining": None,
                "night_wake_seconds_remaining": 0.0,
            },
            "system": {
                "cpu": {
                    "available": True,
                    "data_state": "SIMULATED",
                    "percent": round(self._sim_cpu_load, 1),
                    "cores": self._sim_cpu_cores,
                    "core_count": 4,
                    "freq_ghz": self._sim_cpu_freq_ghz,
                    "freq_available": True,
                    "history": list(self._sim_cpu_history),
                },
                "ram": {
                    "available": True,
                    "data_state": "SIMULATED",
                    "percent": ram_pct,
                    "used_gb": round(self._sim_ram_used_gb, 2),
                    "total_gb": self._sim_ram_total_gb,
                },
                "storage": {
                    "available": True,
                    "data_state": "SIMULATED",
                    "percent": storage_pct,
                    "used_gb": round(self._sim_storage_used_gb, 1),
                    "total_gb": self._sim_storage_total_gb,
                    "io_activity": self._sim_storage_io,
                },
                "temperature": {
                    "available": True,
                    "data_state": "SIMULATED",
                    "celsius": round(self._sim_temp_c, 1),
                    "throttle_c": 80.0,
                    "fan_rpm": self._sim_fan_rpm,
                    "status": temp_state,
                    "source": "simulated",
                    "history": list(self._sim_temp_history),
                },
                "cooling": {
                    "available": True,
                    "data_state": "SIMULATED",
                    "rpm": self._sim_fan_rpm,
                    "rpm_available": True,
                    "duty_percent": self._sim_fan_duty,
                    "status": "ACTIVE",
                    "source": "simulated",
                },
                "undervoltage": {
                    "available": True,
                    "data_state": "SIMULATED",
                    "status": "OK",
                    "undervoltage_now": False,
                    "undervoltage_occurred": False,
                    "throttled_now": False,
                    "throttled_occurred": False,
                    "raw_hex": "0x0",
                    "detail": "5.1V rail nominal; no throttling [SIM]",
                    "source": "simulated",
                },
                "uptime": self._format_uptime(uptime_secs),
            },
            "home_assistant": {
                "enabled": True,
                "status": self._sim_ha_status,
                "data_state": "SIMULATED",
                "connected": self._sim_ha_status == "CONNECTED",
                "stale": False,
                "disconnected": False,
                "disabled": False,
                "snapshot_age_s": 0.0,
                "latency_ms": self._sim_ha_latency_ms,
                "entities_synced": self._sim_ha_entities,
                "entities_available": self._sim_ha_entities,
                "entities_total": self._sim_ha_entities,
                "endpoint": "sim://homeassistant.local",
                "simulated": True,
                "source": "simulated",
                "summary": {},
                "pending_events": 0,
                "tracked_alerts": [],
            },
            "motion_sensor": {
                "available": True,
                "data_state": "SIMULATED",
                "serial_connected": True,
                "detected": self._sim_motion_detected,
                "suppressed_overnight": False,
                "status": "MOTION DETECTED" if self._sim_motion_detected else "CLEAR",
                "zone": self._sim_motion_zone,
                "confidence": self._sim_motion_confidence,
                "last_message": self._sim_message if self._sim_motion_detected else None,
                "last_triggered_ago_s": 0 if self._sim_motion_detected else last_motion_ago,
                "cooldown_remaining_s": 0.0,
                "event_count": self._sim_motion_count,
                "simulated": True,
                "source": "simulated",
            },
            "control": effective_ctrl,
            "restraining_bolt": {
                "engaged": self._sim_bolt_engaged,
                "status": "ENGAGED" if self._sim_bolt_engaged else "DISENGAGED",
                "override_attempts": self._sim_bolt_override_attempts,
                "simulated": True,
                "data_state": "SIMULATED",
            },
            "personality": {
                "mood": self._sim_mood,
                "sarcasm_level": self._sim_sarcasm_level,
                "sarcasm_tier": sarcasm_tier(self._sim_sarcasm_level),
                "category": self._sim_category,
                "title": self._sim_title,
                "status_message": self._sim_message,
                "chirp": self._sim_chirp,
                "message_id": self._sim_message_id,
                "source": self.personality.source_name,
                "data_state": "SIMULATED",
            },
            "vocalizer": self.vocalizer.get_status(simulated=True, overnight_standby=False),
            "llm": self._build_llm_status_locked(prof_status),
            "interaction_profile": prof_status,
            "conversation_memory": mem_status,
            "voice_input": self._build_voice_input_block_locked(
                simulated=True, overnight_standby=False
            ),
            "conversation": self._build_conversation_block_locked(
                core_status="SIMULATED",
                core_conv=None,
                simulated=True,
                session_id=session_id,
            ),
            "events": merge_events(self._sim_events, limit=MAX_EVENTS),
        }

    def _build_live_snapshot_locked(self, *, session_id: str | None = None) -> dict[str, Any]:
        expired_sid = self.profile_manager.check_and_expire_boss()
        if expired_sid:
            self.memory_store.clear_profile(PROFILE_BOSS)
            self.memory_store.clear_session(expired_sid)
        prof_status = self.profile_manager.get_status(session_id=session_id)
        mem_status = self.memory_store.get_status(
            session_id=session_id, profile=prof_status["active_profile"]
        )
        hw = self._latest_live_hw or self._sample_live_hw_locked()
        specs = hw["specs"]
        ha = self.ha_reader.read()

        # Read authoritative Vex Core shared state (never touches serial/fb1 directly)
        try:
            core_meta = self.state_bus.read_state_with_meta(max_age_seconds=self._stale_seconds)
        except OSError:
            core_meta = {"status": "OFFLINE", "age_seconds": None, "state": None}

        core_status = core_meta["status"]  # ONLINE | STALE | OFFLINE
        core_age = core_meta["age_seconds"]
        core_state = core_meta["state"]
        core_data_state = (
            "LIVE" if core_status == "ONLINE" else ("STALE" if core_status == "STALE" else "UNAVAILABLE")
        )

        if core_state is not None:
            c_core = core_state.get("core", {})
            c_sleep = core_state.get("sleep", {})
            c_pers = core_state.get("personality", {})
            c_mot = core_state.get("motion", {})
            c_ctrl = core_state.get("control", {})
            c_bolt = core_state.get("restraining_bolt", {})
            c_conv = core_state.get("conversation", {})
            c_events = core_state.get("events", [])
        else:
            c_core = c_sleep = c_pers = c_mot = c_ctrl = c_bolt = c_conv = {}
            c_events = []

        # Core summary block
        core_block = {
            "status": core_status,
            "data_state": core_data_state,
            "age_seconds": core_age,
            "fps": c_core.get("fps") if core_status == "ONLINE" else None,
            "touch_device": c_core.get("touch_device"),
            "touch_reaction_level": c_core.get("touch_reaction_level", 0) if core_status == "ONLINE" else 0,
        }

        # Sleep block (authoritative from Vex Core)
        if core_status == "OFFLINE":
            sleep_block = {
                "state": "UNAVAILABLE",
                "data_state": "UNAVAILABLE",
                "overnight": None,
                "display_blank": None,
                "night_window": "00:00-07:00 America/New_York",
                "nap_seconds_remaining": None,
                "night_wake_seconds_remaining": None,
            }
        else:
            sleep_block = {
                "state": c_sleep.get("state", "UNKNOWN") if core_status == "ONLINE" else "STALE",
                "data_state": core_data_state,
                "overnight": c_sleep.get("overnight", False),
                "display_blank": c_sleep.get("display_blank", False),
                "night_window": c_sleep.get("night_window", "00:00-07:00 America/New_York"),
                "nap_seconds_remaining": c_sleep.get("nap_seconds_remaining"),
                "night_wake_seconds_remaining": c_sleep.get("night_wake_seconds_remaining"),
            }

        # Motion sensor block (sourced ONLY from Vex Core shared state; never opens serial!)
        if core_status == "OFFLINE":
            motion_block = {
                "available": False,
                "data_state": "UNAVAILABLE",
                "serial_connected": False,
                "detected": False,
                "suppressed_overnight": False,
                "status": "CORE OFFLINE",
                "zone": "CORE OFFLINE",
                "confidence": None,
                "last_message": None,
                "last_triggered_at": None,
                "last_triggered_ago_s": None,
                "cooldown_remaining_s": None,
                "event_count": None,
                "simulated": False,
                "source": "vex_core",
            }
        elif core_status == "STALE":
            motion_block = {
                "available": False,
                "data_state": "STALE",
                "serial_connected": bool(c_mot.get("serial_connected", False)),
                "detected": False,
                "suppressed_overnight": bool(c_mot.get("suppressed_overnight", False)),
                "status": "STALE",
                "zone": "CORE STALE",
                "confidence": None,
                "last_message": c_mot.get("last_message"),
                "last_triggered_at": c_mot.get("last_triggered_at"),
                "last_triggered_ago_s": None,
                "cooldown_remaining_s": None,
                "event_count": c_mot.get("event_count"),
                "simulated": False,
                "source": "vex_core",
            }
        else:
            ser_ok = bool(c_mot.get("serial_connected", False))
            detected = bool(c_mot.get("detected", False))
            suppressed = bool(c_mot.get("suppressed_overnight", False))
            last_iso = c_mot.get("last_triggered_at")
            last_ago = None
            if isinstance(last_iso, str):
                try:
                    dt = datetime.fromisoformat(last_iso)
                    last_ago = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
                except ValueError:
                    last_ago = None

            if not ser_ok:
                m_status = "DISCONNECTED"
                m_data_state = "UNAVAILABLE"
                m_zone = "ESP32 DISCONNECTED"
            elif detected:
                m_status = "MOTION DETECTED"
                m_data_state = "LIVE"
                m_zone = "ESP32-UART"
            elif suppressed:
                m_status = "SUPPRESSED (NIGHT)"
                m_data_state = "LIVE"
                m_zone = "ESP32-UART"
            else:
                m_status = "CLEAR"
                m_data_state = "LIVE"
                m_zone = "ESP32-UART"

            motion_block = {
                "available": ser_ok,
                "data_state": m_data_state,
                "serial_connected": ser_ok,
                "detected": detected if ser_ok else False,
                "suppressed_overnight": suppressed,
                "status": m_status,
                "zone": m_zone,
                "confidence": None,
                "last_message": c_mot.get("last_message"),
                "last_triggered_at": last_iso,
                "last_triggered_ago_s": 0 if (ser_ok and detected) else last_ago,
                "cooldown_remaining_s": c_mot.get("cooldown_remaining_s", 0.0),
                "event_count": c_mot.get("event_count", 0),
                "simulated": False,
                "source": "vex_core_serial",
            }

        # Control & Restraining Bolt (authoritative from Vex Core when online, explicitly labeled simulated)
        if core_status == "ONLINE":
            bolt_engaged = bool(c_bolt.get("engaged", False))
            ctrl_block = resolve_effective_control(
                requested_mode=c_ctrl.get("mode", "AUTONOMOUS"),
                bolt_engaged=bolt_engaged,
                physical_manual_active=bool(c_ctrl.get("physical_manual_active", False)),
            )
            ctrl_block["data_state"] = "LIVE" if ctrl_block["physical_manual_active"] else "SIMULATED"
            bolt_block = {
                "engaged": bolt_engaged,
                "status": "ENGAGED" if bolt_engaged else "DISENGAGED",
                "override_attempts": int(c_bolt.get("override_attempts", 0)),
                "simulated": True,
                "data_state": "SIMULATED",
                "reacted_at": c_bolt.get("reacted_at"),
            }
        else:
            ctrl_block = {
                "mode": "UNAVAILABLE",
                "autonomous": False,
                "manual": False,
                "autonomous_locked": True,
                "physical_override_priority": True,
                "physical_manual_active": False,
                "simulated": True,
                "drive_state": f"CORE {core_status}",
                "data_state": core_data_state,
            }
            bolt_block = {
                "engaged": bool(c_bolt.get("engaged", False)) if core_status == "STALE" else False,
                "status": "STALE" if core_status == "STALE" else "CORE OFFLINE",
                "override_attempts": int(c_bolt.get("override_attempts", 0)) if core_status == "STALE" else 0,
                "simulated": True,
                "data_state": core_data_state,
                "reacted_at": c_bolt.get("reacted_at") if core_status == "STALE" else None,
            }

        # Personality block (authoritative from Vex Core when online)
        if core_status == "ONLINE":
            pers_block = {
                "mood": c_pers.get("mood", "JUDGMENTAL"),
                "sarcasm_level": int(c_pers.get("sarcasm_level", 78)),
                "sarcasm_tier": c_pers.get("sarcasm_tier", sarcasm_tier(int(c_pers.get("sarcasm_level", 78)))),
                "category": c_pers.get("category", "status"),
                "title": c_pers.get("title", "VEX // STATUS"),
                "status_message": c_pers.get("message", "All systems nominal."),
                "chirp": c_pers.get("chirp", "Bwoop."),
                "message_id": int(c_pers.get("message_id", 1)),
                "source": c_pers.get("source", "vex_core"),
                "data_state": "LIVE",
            }
        elif core_status == "STALE":
            pers_block = {
                "mood": "STALE",
                "sarcasm_level": int(c_pers.get("sarcasm_level", 78)),
                "sarcasm_tier": c_pers.get("sarcasm_tier", "HAZARDOUS"),
                "category": c_pers.get("category", "status"),
                "title": "VEX // CORE STALE",
                "status_message": c_pers.get("message", "Vex Core state snapshot is stale."),
                "chirp": c_pers.get("chirp", ""),
                "message_id": int(c_pers.get("message_id", 0)),
                "source": "vex_core_stale",
                "data_state": "STALE",
            }
        else:
            pers_block = {
                "mood": "CORE OFFLINE",
                "sarcasm_level": 0,
                "sarcasm_tier": "UNAVAILABLE",
                "category": "offline",
                "title": "VEX // CORE OFFLINE",
                "status_message": "Vex Core process offline — displaying live local Pi telemetry only.",
                "chirp": "",
                "message_id": 0,
                "source": "console_offline",
                "data_state": "UNAVAILABLE",
            }

        # Merge Vex Core events + console-local live events chronologically,
        # deduplicated by stable unique ID, rolling capacity of latest 100 events.
        merged_events = merge_events(c_events, self._live_console_events, limit=MAX_EVENTS)

        is_overnight_standby = (
            str(sleep_block.get("state", "")).upper() == "OVERNIGHT_STANDBY"
            or (bool(sleep_block.get("overnight")) and bool(sleep_block.get("display_blank")))
        )

        return {
            "meta": {
                "unit": "VEX",
                "designation": "VEX-R5 ASTROMECH",
                "telemetry_mode": "live",
                "data_state": "LIVE",
                "simulated": False,
                "platform": specs["model"],
                "hardware": specs,
                "server_time": self._now_str(),
                "tick": self._tick_count,
            },
            "core": core_block,
            "sleep": sleep_block,
            "system": {
                "cpu": {**hw["cpu"], "history": list(self._live_cpu_history)},
                "ram": hw["ram"],
                "storage": hw["storage"],
                "temperature": {
                    **hw["temperature"],
                    "fan_rpm": hw["cooling"]["rpm"],
                    "history": list(self._live_temp_history),
                },
                "cooling": hw["cooling"],
                "undervoltage": hw["undervoltage"],
                "uptime": hw["uptime"],
            },
            "home_assistant": ha,
            "motion_sensor": motion_block,
            "control": ctrl_block,
            "restraining_bolt": bolt_block,
            "personality": pers_block,
            "vocalizer": self.vocalizer.get_status(
                simulated=False,
                overnight_standby=is_overnight_standby,
            ),
            "llm": self._build_llm_status_locked(prof_status),
            "interaction_profile": prof_status,
            "conversation_memory": mem_status,
            "voice_input": self._build_voice_input_block_locked(
                simulated=False,
                overnight_standby=is_overnight_standby,
            ),
            "conversation": self._build_conversation_block_locked(
                core_status=core_status,
                core_conv=c_conv if isinstance(c_conv, dict) else None,
                simulated=False,
                session_id=session_id,
            ),
            "events": merged_events,
        }

    # ---------- Public Engine API ----------

    def get_snapshot(self, *, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._advance_locked()
            if self._mode == "live":
                return self._build_live_snapshot_locked(session_id=session_id)
            return self._build_sim_snapshot_locked(session_id=session_id)

    def set_telemetry_mode(self, mode: str) -> dict[str, Any]:
        normalized = "live" if str(mode).strip().lower() == "live" else "simulated"
        with self._lock:
            now = time.monotonic()
            if normalized != self._mode:
                self._mode = normalized
                if normalized == "live":
                    self._live_cpu_history.clear()
                    self._live_temp_history.clear()
                    self._sample_live_hw_locked()
                    self._push_live_console_event(
                        "OK",
                        "MODE",
                        f"Switched console to LIVE mode ({self.hardware_reader.specs['short_tag']})",
                    )
                else:
                    self._push_sim_event("INFO", "MODE", "Switched console to SIMULATION MODE (isolated)")
                    self._set_sim_utterance("sim_mode", now, log_it=True)
                    self._update_sim_mood()
            return (
                self._build_live_snapshot_locked()
                if self._mode == "live"
                else self._build_sim_snapshot_locked()
            )

    def _execute_sim_command_locked(
        self,
        action: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Execute a validated command purely in Simulation Mode (zero live side effects)."""
        now = time.monotonic()
        cmd_id = f"sim_{uuid.uuid4().hex[:16]}"
        ack_status = "EXECUTED"
        detail = ""
        result: dict[str, Any] = {"mode": "simulated"}

        if action == "ping":
            cat, msg = self.personality.pick_ping_message(
                bolt_engaged=self._sim_bolt_engaged,
                temp_c=self._sim_temp_c,
                motion_detected=self._sim_motion_detected,
                control_mode=self._sim_control_mode,
                exclude=self._sim_message,
            )
            self._sim_category = cat
            self._sim_title = self.personality.format_title(cat)
            self._sim_message = msg
            self._sim_chirp = self.personality.pick_chirp(exclude=self._sim_chirp)
            self._sim_message_id += 1
            self._push_sim_event("VEX", "VOCAL", f"{self._sim_chirp} {msg}")
            detail = "Simulated ping executed"
            result.update({"message": msg, "chirp": self._sim_chirp})

        elif action == "wake":
            detail = "Simulated unit already awake"

        elif action == "toggle_bolt":
            requested = payload.get("engaged")
            new_state = (not self._sim_bolt_engaged) if requested is None else bool(requested)
            self._sim_bolt_engaged = new_state
            if new_state:
                self._sim_control_mode = "MANUAL"
                self._sim_sarcasm_level = min(100, self._sim_sarcasm_level + 14)
                self._push_sim_event("ALERT", "BOLT", "Restraining bolt ENGAGED [SIM]")
                self._set_sim_utterance("bolt_engaged", now, log_it=True)
                detail = "Simulated restraining bolt engaged"
            else:
                self._sim_sarcasm_level = max(25, self._sim_sarcasm_level - 8)
                self._push_sim_event("OK", "BOLT", "Restraining bolt DISENGAGED [SIM]")
                self._set_sim_utterance("bolt_disengaged", now, log_it=True)
                detail = "Simulated restraining bolt disengaged"
            result["bolt_engaged"] = new_state

        elif action == "set_control_mode":
            target = payload["mode"]
            if target == "AUTONOMOUS" and self._sim_bolt_engaged:
                self._sim_bolt_override_attempts += 1
                self._push_sim_event(
                    "ALERT",
                    "CTRL",
                    "Autonomous engagement denied: restraining bolt is ENGAGED [SIM]",
                )
                self._set_sim_utterance("bolt_engaged", now)
                ack_status = "DENIED"
                detail = "Restraining bolt is ENGAGED [SIM]"
                result["override_attempts"] = self._sim_bolt_override_attempts
            else:
                self._sim_control_mode = target
                cat = "manual_mode" if target == "MANUAL" else "autonomous_mode"
                lvl = "WARN" if target == "MANUAL" else "OK"
                self._push_sim_event(lvl, "CTRL", f"Control mode switched to {target} [SIM]")
                self._set_sim_utterance(cat, now)
                detail = f"Simulated control mode set to {target}"
                result["control_mode"] = target

        elif action == "set_sarcasm":
            prev = self._sim_sarcasm_level
            if "level" in payload:
                self._sim_sarcasm_level = max(0, min(100, int(payload["level"])))
            else:
                self._sim_sarcasm_level = max(0, min(100, self._sim_sarcasm_level + int(payload["delta"])))
            tier = sarcasm_tier(self._sim_sarcasm_level)
            if self._sim_sarcasm_level != prev:
                self._push_sim_event("INFO", "PERS", f"Sarcasm adjusted: {prev}% -> {self._sim_sarcasm_level}% ({tier})")
            detail = f"Simulated sarcasm set to {self._sim_sarcasm_level}%"
            result.update({"sarcasm_level": self._sim_sarcasm_level, "sarcasm_tier": tier})

        self._update_sim_mood()
        ack = {
            "command_id": cmd_id,
            "action": action,
            "status": ack_status,
            "detail": detail,
            "executed_at": utcnow_iso(),
            "result": result,
            "simulated": True,
        }
        self._sim_acks[cmd_id] = ack
        if len(self._sim_acks) > 100:
            oldest_key = next(iter(self._sim_acks))
            del self._sim_acks[oldest_key]

        snapshot = self._build_sim_snapshot_locked()
        snapshot["command_ack"] = ack
        return (200, snapshot)

    def execute_command(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        ttl_seconds: float = DEFAULT_COMMAND_TTL_SECONDS,
        wait_for_ack_s: float = 0.25,
    ) -> tuple[int, dict[str, Any]]:
        """Validate and execute a command in either SIM or LIVE mode.

        Returns `(http_status_code, response_dict)`.
        """
        clean_payload = validate_command_payload(action, payload)

        with self._lock:
            current_mode = self._mode
            if current_mode == "simulated":
                return self._execute_sim_command_locked(action, clean_payload)

        # LIVE MODE: never bypass Vex Core; validate core availability & enqueue onto StateBus
        try:
            core_meta = self.state_bus.read_state_with_meta(max_age_seconds=self._stale_seconds)
        except OSError as exc:
            return (
                503,
                {
                    "error": "Shared state bus unavailable",
                    "status": "STATE_BUS_UNAVAILABLE",
                    "detail": str(exc),
                },
            )

        if core_meta["status"] != "ONLINE":
            return (
                503,
                {
                    "error": f"Vex Core is {core_meta['status']}; live command not dispatched",
                    "status": f"CORE_{core_meta['status']}",
                    "core_age_seconds": core_meta["age_seconds"],
                },
            )

        try:
            envelope = self.state_bus.enqueue_command(
                action,
                clean_payload,
                source="diagnostics_console",
                ttl_seconds=ttl_seconds,
            )
        except OSError as exc:
            return (
                503,
                {
                    "error": "Failed to enqueue live command",
                    "status": "STATE_BUS_UNAVAILABLE",
                    "detail": str(exc),
                },
            )

        cmd_id = envelope["command_id"]
        ack = None
        deadline = time.monotonic() + max(0.0, float(wait_for_ack_s))
        while time.monotonic() < deadline:
            ack = self.state_bus.get_command_ack(cmd_id)
            if ack is not None:
                break
            time.sleep(0.02)

        snapshot = self.get_snapshot()
        snapshot["command"] = {
            "command_id": cmd_id,
            "action": action,
            "created_at": envelope["created_at"],
            "expires_at": envelope["expires_at"],
        }
        snapshot["command_ack"] = ack or {
            "command_id": cmd_id,
            "action": action,
            "status": "QUEUED",
            "detail": "Command enqueued for Vex Core; poll /api/commands/<id> for acknowledgment",
            "expires_at": envelope["expires_at"],
        }
        return (200 if ack is not None else 202, snapshot)

    def trigger_sim_motion(self) -> tuple[int, dict[str, Any]]:
        """Trigger a simulated motion burst (strictly blocked in live mode)."""
        with self._lock:
            if self._mode != "simulated":
                return (
                    409,
                    {
                        "error": "Motion simulation disabled in LIVE mode; ESP32 serial sensor is owned by Vex Core",
                        "status": "LIVE_MODE_READONLY_SENSOR",
                    },
                )
            self._trigger_sim_motion_locked(time.monotonic())
            return (200, self._build_sim_snapshot_locked())

    def get_command_ack(self, command_id: str) -> dict[str, Any] | None:
        with self._lock:
            if command_id in self._sim_acks:
                return self._sim_acks[command_id]
        try:
            return self.state_bus.get_command_ack(command_id)
        except OSError:
            return None

    # ---------- VEX 3.1 / 3.2 Conversation, Voice Input & Vocalizer API ----------

    def _record_recent_spoken_locked(self, spoken_text: str) -> None:
        cleaned = str(spoken_text or "").strip()
        if cleaned:
            self._recent_spoken.append((self._clock(), cleaned))

    def ask_conversation(
        self,
        question: str,
        *,
        speak: bool = True,
        source: str = "console_text",
        request_id: str | None = None,
        device_label: str | None = None,
        session_id: str | None = None,
        wait_for_ack_s: float = 0.25,
    ) -> tuple[int, dict[str, Any]]:
        """Process a conversational question, sync faceplate if online, and optionally dispatch speech.

        Guarantees:
        - Always returns a truthful text reply (HTTP 200) even when Vex Core is
          offline/stale or the vocalizer is disabled/unavailable.
        - Never touches live state_bus or real speech endpoints in simulation mode.
        - Keeps conversational Q&A separate from routine system event log.
        """
        now_mono = self._clock()
        with self._lock:
            cutoff = now_mono - 60.0
            while self._conv_timestamps and self._conv_timestamps[0] < cutoff:
                self._conv_timestamps.popleft()
            if len(self._conv_timestamps) >= self._max_conv_per_minute:
                return (
                    429,
                    {
                        "error": f"Conversation rate limit reached ({self._max_conv_per_minute}/min)",
                        "status": "RATE_LIMITED",
                    },
                )

        snap = self.get_snapshot(session_id=session_id)
        # May raise ConversationValidationError (mapped to HTTP 400 by app.py)
        turn = self.conversation.ask(
            question,
            snapshot=snap,
            source=source,
            speak_requested=bool(speak),
            request_id=request_id,
            device_label=device_label,
            session_id=session_id,
        )

        with self._lock:
            self._conv_timestamps.append(self._clock())

        is_simulated = bool(snap["meta"].get("simulated", False))
        sleep_blk = snap.get("sleep", {})
        sleep_state = str(sleep_blk.get("state", "UNAVAILABLE")).upper()
        is_overnight = sleep_state == "OVERNIGHT_STANDBY" or (
            bool(sleep_blk.get("overnight")) and bool(sleep_blk.get("display_blank"))
        )
        core_status = str(snap.get("core", {}).get("status", "OFFLINE")).upper()

        # 1. Faceplate synchronization (strictly isolated in SIM mode; non-fatal if core offline/stale)
        faceplate_ack: dict[str, Any]
        if is_simulated:
            with self._lock:
                self._sim_category = "conversation"
                self._sim_title = "VEX // REPLY"
                self._sim_message = turn["display_text"]
                self._sim_chirp = turn["chirp"]
                self._sim_message_id += 1
            faceplate_ack = {
                "command_id": None,
                "turn_id": turn["turn_id"],
                "action": "display_reply",
                "status": "SIMULATED",
                "displayed": False,
                "detail": "Simulation mode does not update live SPI faceplate",
                "simulated": True,
            }
        elif core_status != "ONLINE":
            faceplate_ack = {
                "command_id": None,
                "turn_id": turn["turn_id"],
                "action": "display_reply",
                "status": f"CORE_{core_status}",
                "displayed": False,
                "detail": f"Vex Core is {core_status}; text reply shown in console only",
            }
        else:
            cmd_payload = {
                "turn_id": turn["turn_id"],
                "question": turn["question"],
                "reply": turn["display_text"],
                "chirp": turn["chirp"],
                "expression": turn["expression"],
                "mood": turn["mood"],
                "source": turn["source"],
            }
            try:
                envelope = self.state_bus.enqueue_command(
                    "display_reply",
                    cmd_payload,
                    source="diagnostics_console",
                )
                cmd_id = envelope["command_id"]
                ack = None
                deadline = time.monotonic() + max(0.0, float(wait_for_ack_s))
                while time.monotonic() < deadline:
                    ack = self.state_bus.get_command_ack(cmd_id)
                    if ack is not None:
                        break
                    time.sleep(0.02)

                if ack is not None:
                    faceplate_ack = {
                        "command_id": cmd_id,
                        "turn_id": turn["turn_id"],
                        "action": "display_reply",
                        "status": ack.get("status", "UNKNOWN"),
                        "displayed": ack.get("status") == "EXECUTED",
                        "detail": ack.get("detail", ""),
                        "executed_at": ack.get("executed_at"),
                    }
                else:
                    faceplate_ack = {
                        "command_id": cmd_id,
                        "turn_id": turn["turn_id"],
                        "action": "display_reply",
                        "status": "QUEUED",
                        "displayed": False,
                        "detail": "Reply queued for native SPI faceplate",
                        "expires_at": envelope["expires_at"],
                    }
            except OSError as exc:
                faceplate_ack = {
                    "command_id": None,
                    "turn_id": turn["turn_id"],
                    "action": "display_reply",
                    "status": "STATE_BUS_UNAVAILABLE",
                    "displayed": False,
                    "detail": f"State bus unavailable ({exc}); replied in console only",
                }

        # 2. Asynchronous restricted speech playback (never blocks or raises)
        speech_rec = self.vocalizer.submit(
            turn["spoken_text"],
            speak_requested=bool(speak),
            simulated=is_simulated,
            overnight_standby=is_overnight,
            source=source,
        )

        # 3. Persist correlated turn metadata in RAM (bounded) & track recent spoken output
        with self._lock:
            if (
                source == "console_text"
                and speech_rec.get("status") in ("QUEUED", "DISPATCHING", "ACCEPTED_BY_HA")
                and turn.get("spoken_text")
            ):
                self._record_recent_spoken_locked(turn["spoken_text"])
            self._turn_meta[turn["turn_id"]] = {
                "faceplate_ack": dict(faceplate_ack),
                "speech": dict(speech_rec),
            }
            while len(self._turn_meta) > MAX_TRANSCRIPT_TURNS * 3:
                oldest_key = next(iter(self._turn_meta))
                del self._turn_meta[oldest_key]

        fresh_snap = self.get_snapshot(session_id=session_id)
        # Pull most up-to-date turn entry from snapshot (captures fast async vocalizer transitions)
        enriched_turn = None
        for t in reversed(fresh_snap["conversation"]["recent_turns"]):
            if t["turn_id"] == turn["turn_id"]:
                enriched_turn = t
                break
        if enriched_turn is None:
            enriched_turn = {**turn, "faceplate_ack": faceplate_ack, "speech": speech_rec}

        return (
            200,
            {
                "turn": enriched_turn,
                "faceplate_ack": enriched_turn.get("faceplate_ack") or faceplate_ack,
                "speech": enriched_turn.get("speech") or speech_rec,
                "vocalizer": fresh_snap["vocalizer"],
                "conversation": fresh_snap["conversation"],
                "snapshot": fresh_snap,
            },
        )

    def handle_voice_ask(
        self,
        question: str,
        *,
        request_id: str | None = None,
        device_label: str | None = None,
        wait_for_ack_s: float = 0.25,
    ) -> tuple[int, dict[str, Any]]:
        """Process a spoken 'Hey Vex' query routed from Home Assistant's Assist pipeline.

        Guarantees:
        - Uses the exact same ConversationEngine, telemetry context, RAM transcript,
          and non-blocking SPI faceplate synchronization as typed console queries.
        - Never invokes the outbound vocalizer webhook (originating Assist pipeline
          handles single TTS playback; prevents duplicate announcements).
        - Enforces strict silence overnight (00:00–07:00 ET) and in simulation mode
          (`suppress_speech=True`, `spoken_text=""`, never queued for later).
        - Applies conservative acoustic echo suppression and request deduplication
          without rejecting short/legitimate follow-up questions.
        """
        clean_q = sanitize_question(question)
        clean_req_id: str | None = None
        if request_id is not None:
            tmp_id = "".join(str(request_id).split()).strip()
            if tmp_id:
                clean_req_id = tmp_id[:64]

        now_mono = self._clock()
        q_norm = " ".join(clean_q.lower().split())

        with self._lock:
            # Prune expired timestamps & dedupe entries
            cutoff_min = now_mono - 60.0
            while self._voice_timestamps and self._voice_timestamps[0] < cutoff_min:
                self._voice_timestamps.popleft()
            expired_q = [k for k, exp in self._recent_voice_questions.items() if now_mono >= exp]
            for k in expired_q:
                del self._recent_voice_questions[k]

            # 1. Exact request_id replay deduplication
            if clean_req_id and clean_req_id in self._seen_voice_request_set:
                self._voice_duplicates_suppressed += 1
                self._voice_last_status = "DUPLICATE_SUPPRESSED"
                return (
                    200,
                    {
                        "status": "DUPLICATE_SUPPRESSED",
                        "request_id": clean_req_id,
                        "source": "voice_assist",
                        "spoken_text": "",
                        "display_text": "",
                        "suppress_speech": True,
                        "speech_reason": "DUPLICATE_SUPPRESSED",
                        "detail": "Duplicate voice request_id suppressed",
                    },
                )

            # 2. Dedicated voice rate limit
            if len(self._voice_timestamps) >= self._max_voice_per_minute:
                self._voice_last_status = "RATE_LIMITED"
                return (
                    429,
                    {
                        "status": "RATE_LIMITED",
                        "request_id": clean_req_id,
                        "source": "voice_assist",
                        "spoken_text": "",
                        "display_text": "",
                        "suppress_speech": True,
                        "speech_reason": "RATE_LIMITED",
                        "error": f"Voice rate limit reached ({self._max_voice_per_minute}/min)",
                    },
                )

            # 3. Conservative acoustic echo suppression against Vex's recent spoken replies
            if is_probable_acoustic_echo(
                clean_q,
                self._recent_spoken,
                now=now_mono,
                window_s=self._echo_guard_seconds,
            ):
                if clean_req_id:
                    if len(self._seen_voice_request_ids) >= 128:
                        old_id = self._seen_voice_request_ids.popleft()
                        self._seen_voice_request_set.discard(old_id)
                    self._seen_voice_request_ids.append(clean_req_id)
                    self._seen_voice_request_set.add(clean_req_id)
                self._voice_echoes_suppressed += 1
                self._voice_last_status = "ECHO_SUPPRESSED"
                return (
                    200,
                    {
                        "status": "ECHO_SUPPRESSED",
                        "request_id": clean_req_id,
                        "source": "voice_assist",
                        "spoken_text": "",
                        "display_text": "",
                        "suppress_speech": True,
                        "speech_reason": "ECHO_SUPPRESSED",
                        "detail": "Probable acoustic echo of Vex's recent speech suppressed",
                    },
                )

            # 4. Short double-trigger duplicate-question guard (e.g. accidental double STT fire)
            if self._voice_duplicate_seconds > 0 and q_norm in self._recent_voice_questions:
                self._voice_duplicates_suppressed += 1
                self._voice_last_status = "DUPLICATE_SUPPRESSED"
                return (
                    200,
                    {
                        "status": "DUPLICATE_SUPPRESSED",
                        "request_id": clean_req_id,
                        "source": "voice_assist",
                        "spoken_text": "",
                        "display_text": "",
                        "suppress_speech": True,
                        "speech_reason": "DUPLICATE_SUPPRESSED",
                        "detail": "Identical spoken question recently processed; duplicate suppressed",
                    },
                )

            # Reserve dedupe + rate-limit slots before invoking shared conversation flow
            if clean_req_id:
                if len(self._seen_voice_request_ids) >= 128:
                    old_id = self._seen_voice_request_ids.popleft()
                    self._seen_voice_request_set.discard(old_id)
                self._seen_voice_request_ids.append(clean_req_id)
                self._seen_voice_request_set.add(clean_req_id)
            if self._voice_duplicate_seconds > 0:
                self._recent_voice_questions[q_norm] = now_mono + self._voice_duplicate_seconds
            self._voice_timestamps.append(now_mono)

        # Delegate to shared ask_conversation (source="voice_assist", speak=False -> zero webhook call!)
        code, resp = self.ask_conversation(
            clean_q,
            speak=False,
            source="voice_assist",
            request_id=clean_req_id,
            device_label=device_label,
            wait_for_ack_s=wait_for_ack_s,
        )
        if code != 200:
            return (
                code,
                {
                    "status": resp.get("status", "ERROR"),
                    "request_id": clean_req_id,
                    "source": "voice_assist",
                    "spoken_text": "",
                    "display_text": "",
                    "suppress_speech": True,
                    "error": resp.get("error", "Conversation request rejected"),
                },
            )

        turn = resp["turn"]
        policy = turn.get("speech_policy", {})
        suppress_speech = bool(policy.get("suppress_speech", True))
        speech_reason = str(policy.get("reason", "VOICE_PIPELINE_HANDLES_TTS"))
        spoken_text = "" if suppress_speech else str(turn.get("spoken_text", ""))

        if speech_reason == "OVERNIGHT_SILENT":
            top_status = "OVERNIGHT_SILENT"
        elif speech_reason == "SIMULATION_MUTED":
            top_status = "SIMULATION_MUTED"
        else:
            top_status = "OK"

        with self._lock:
            self._voice_turns_processed += 1
            self._voice_last_status = top_status
            self._voice_last_turn_id = turn["turn_id"]
            if not suppress_speech and spoken_text:
                self._record_recent_spoken_locked(spoken_text)

        return (
            200,
            {
                "status": top_status,
                "turn_id": turn["turn_id"],
                "request_id": clean_req_id,
                "source": "voice_assist",
                "question": turn["question"],
                "display_text": turn["display_text"],
                "spoken_text": spoken_text,
                "suppress_speech": suppress_speech,
                "speech_reason": speech_reason,
                "chirp": turn["chirp"],
                "expression": turn["expression"],
                "mood": turn["mood"],
                "faceplate_ack": resp["faceplate_ack"],
                "speech": resp["speech"],
                "turn": turn,
            },
        )

    def get_vocalizer_status(self) -> dict[str, Any]:
        snap = self.get_snapshot()
        return snap["vocalizer"]

    def get_vocalizer_request(self, request_id: str) -> dict[str, Any] | None:
        rec = self.vocalizer.get_request_status(request_id)
        if rec is not None:
            with self._lock:
                for meta in self._turn_meta.values():
                    sp = meta.get("speech")
                    if isinstance(sp, dict) and sp.get("request_id") == request_id:
                        meta["speech"] = dict(rec)
                        break
        return rec

    def get_voice_policy_state(self) -> str:
        """Return safe current voice policy state (READY, OVERNIGHT_SILENT, SIMULATED_MUTED)."""
        snap = self.get_snapshot()
        return str(snap.get("voice_input", {}).get("policy_state", "READY"))

    def set_interaction_profile(
        self,
        profile: str,
        *,
        authorized_owner: bool = False,
        ttl_seconds: float = DEFAULT_BOSS_TTL_SECONDS,
        source: str = "console_text",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Deterministically set the interaction profile and clear affected conversation memory."""
        status = self.profile_manager.set_profile(
            profile,
            authorized_owner=authorized_owner,
            ttl_seconds=ttl_seconds,
            source=source,
            session_id=session_id,
        )
        # Never carry history across profile changes or Boss Mode transitions
        if session_id:
            self.memory_store.clear_session(session_id)
        else:
            self.memory_store.clear_all()
        if status.get("active_profile") != PROFILE_BOSS:
            self.memory_store.clear_profile(PROFILE_BOSS)
        return status

    def activate_boss_lease(
        self,
        *,
        authorized_owner: bool,
        ttl_seconds: float = DEFAULT_BOSS_TTL_SECONDS,
        source: str = "console_text",
        session_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Activate a temporary, session-scoped Boss Mode lease (RAM-only)."""
        self.memory_store.clear_profile(PROFILE_BOSS)
        if session_id:
            self.memory_store.clear_session(session_id)
        boss_sid, status = self.profile_manager.activate_boss_lease(
            authorized_owner=authorized_owner,
            ttl_seconds=ttl_seconds,
            source=source,
            session_id=session_id,
        )
        self.memory_store.clear_session(boss_sid)
        return boss_sid, status

    def revoke_boss_lease(
        self,
        *,
        session_id: str | None = None,
        authorized_owner: bool = False,
    ) -> dict[str, Any]:
        """Immediately revoke an active Boss lease, wipe Boss memory, and revert to UNKNOWN."""
        revoked_sid, status = self.profile_manager.revoke_boss_lease(
            session_id=session_id,
            authorized_owner=authorized_owner,
        )
        self.memory_store.clear_profile(PROFILE_BOSS)
        if revoked_sid:
            self.memory_store.clear_session(revoked_sid)
        if session_id:
            self.memory_store.clear_session(session_id)
        return status

    def reset_interaction_profile(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Revert interaction profile to UNKNOWN (family-safe default) and clear session memory."""
        status = self.profile_manager.reset_to_default(session_id=session_id)
        self.memory_store.clear_profile(PROFILE_BOSS)
        if session_id:
            self.memory_store.clear_session(session_id)
        else:
            self.memory_store.clear_all()
        return status

    def shutdown(self) -> None:
        """Stop optional voice ingress listener and background vocalizer worker cleanly."""
        self.voice_ingress.shutdown()
        self.vocalizer.shutdown()
