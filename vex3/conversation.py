"""Shared local conversation engine for VEX 3.1.

Serves both typed diagnostics console queries (`source="console_text"`) and
future spoken queries (`source="voice_assist"`).

Design guarantees:
- Local-first and RAM-only: zero database dependencies, zero SD card writes,
  bounded in-memory conversation transcript (`MAX_TRANSCRIPT_TURNS`).
- Playful verbal sparring partner: preserves Vex's wit, existing personality
  lore (`data/messages_m0_4.json`), chirps, and astromech iris expressions
  without becoming excessively hostile.
- Strict truthfulness: NEVER fabricates live telemetry or Home Assistant values
  when sensors, Vex Core, or snapshots are unavailable, stale, disconnected,
  or intentionally disabled.
- Privacy enforcement: double-filters Home Assistant context through
  `is_privacy_excluded()` so bedrooms, cameras, smoke, CO, and safety nodes
  never leak into responses or future optional AI providers.
- Speech & overnight policies: computes deterministic `speech_policy` and
  `faceplate_policy` so overnight standby stays dark/silent (never queued for
  later), simulation mode stays muted, daytime naps wake cleanly, and future
  voice-pipeline replies avoid double-speaking.
"""

from __future__ import annotations

import abc
import random
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from vex3.conversation_memory import ConversationMemoryStore
from vex3.ha_reader import is_privacy_excluded
from vex3.llm_provider import LLMProvider, OllamaLLMProvider
from vex3.personality_bridge import PersonalityBridge
from vex3.personality_profiles import (
    DEFAULT_INTERACTION_PROFILE,
    PROFILE_BOSS,
    PROFILE_FAMILY,
    PROFILE_GUEST,
    PROFILE_JUNIOR_CREW,
    PROFILE_UNKNOWN,
    ProfileManager,
    build_profile_safe_fallback,
    build_system_prompt_for_profile,
    enforce_profile_output_policy,
)


MAX_QUESTION_CHARS = 200
MAX_DISPLAY_CHARS = 280
MAX_SPOKEN_CHARS = 260
MAX_TRANSCRIPT_TURNS = 10
MAX_DEVICE_LABEL_CHARS = 48
MAX_REQUEST_ID_CHARS = 64

DEFAULT_ECHO_GUARD_SECONDS = 8.0
ECHO_MIN_WORDS = 4
ECHO_MIN_SUBSTRING_CHARS = 18
ECHO_OVERLAP_THRESHOLD = 0.75

VALID_SOURCES = frozenset({"console_text", "voice_assist"})
VALID_EXPRESSIONS = frozenset(
    {"NEUTRAL", "AMUSED", "SMUG", "SUSPICIOUS", "ANNOYED", "ALERT"}
)

_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_WAKE_PHRASE_RE = re.compile(r"\bhey[\s,]+vex\b", re.IGNORECASE)
_ECHO_TOKEN_RE = re.compile(r"[a-z0-9]+")


class ConversationValidationError(ValueError):
    """Raised when an operator question or conversation option is invalid."""


@dataclass(frozen=True)
class ProviderReply:
    """Normalized output returned by any ConversationProvider implementation."""

    intent: str
    display_text: str
    expression: str = "NEUTRAL"
    spoken_text: str | None = None
    mood_hint: str | None = None
    provider_name: str = "local_programmed"


def sanitize_question(raw_text: Any) -> str:
    """Validate and sanitize an incoming typed or spoken question."""
    if not isinstance(raw_text, str):
        raise ConversationValidationError("Question must be a string")
    cleaned = _CTRL_CHARS_RE.sub(" ", raw_text)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        raise ConversationValidationError("Question cannot be empty")
    if len(cleaned) > MAX_QUESTION_CHARS:
        raise ConversationValidationError(
            f"Question exceeds maximum length of {MAX_QUESTION_CHARS} characters"
        )
    return cleaned


def _truncate_clean(text: str, max_chars: int) -> str:
    text = _MULTI_SPACE_RE.sub(" ", str(text)).strip()
    if len(text) <= max_chars:
        return text
    cutoff = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-")
    if not cutoff:
        cutoff = text[: max_chars - 1]
    return cutoff + "."


def format_spoken_text(display_text: str, max_chars: int = MAX_SPOKEN_CHARS) -> str:
    """Convert visual console text into natural, concise TTS-ready speech."""
    spoken = str(display_text)
    # Strip bracketed visual badges and industrial separators
    spoken = re.sub(r"\s*\[(SIM|SIMULATED|LIVE)\]\s*", " ", spoken, flags=re.IGNORECASE)
    spoken = spoken.replace("//", ",")
    # Expand common telemetry units so TTS pronounces them cleanly
    spoken = re.sub(r"(\d+(?:\.\d+)?)\s*°\s*C\b", r"\1 degrees Celsius", spoken)
    spoken = re.sub(r"(\d+(?:\.\d+)?)\s*°\s*F\b", r"\1 degrees Fahrenheit", spoken)
    spoken = re.sub(r"(\d+(?:\.\d+)?)\s*GHz\b", r"\1 gigahertz", spoken)
    spoken = re.sub(r"(\d+(?:\.\d+)?)\s*GB\b", r"\1 gigabytes", spoken)
    spoken = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"\1 percent", spoken)
    spoken = re.sub(r"\bRPM\b", "R P M", spoken)
    spoken = re.sub(r"\bPi-hole\b", "Pi hole", spoken, flags=re.IGNORECASE)
    # Never let Vex's own TTS utter his wake phrase and trigger an acoustic loop
    spoken = _WAKE_PHRASE_RE.sub("Vex", spoken)
    spoken = _CTRL_CHARS_RE.sub(" ", spoken)
    return _truncate_clean(spoken, max_chars)


def _normalize_echo_tokens(text: str) -> tuple[str, list[str]]:
    tokens = _ECHO_TOKEN_RE.findall(str(text).lower())
    meaningful = [tok for tok in tokens if len(tok) >= 3]
    return " ".join(tokens), meaningful


def is_probable_acoustic_echo(
    incoming_text: str,
    recent_spoken: Iterable[tuple[float, str]],
    *,
    now: float,
    window_s: float = DEFAULT_ECHO_GUARD_SECONDS,
) -> bool:
    """Conservative acoustic echo detector for spoken voice input.

    Designed to suppress Vex picking up his own recent TTS playback without
    rejecting short or legitimate operator follow-up questions:
    - Requires at least `ECHO_MIN_WORDS` (4) meaningful words in the incoming
      transcript so concise follow-ups ("What about RAM?", "How is CPU?",
      "Check temps", "Thanks Vex") are never falsely suppressed.
    - Matches only within `window_s` seconds of a recent spoken utterance, and
      requires either a >=18-char verbatim substring match or >=75% lexical
      containment of incoming meaningful words inside Vex's recent reply.
    """
    if window_s <= 0:
        return False
    inc_norm, inc_words = _normalize_echo_tokens(incoming_text)
    if len(inc_words) < ECHO_MIN_WORDS:
        return False

    for spoken_ts, spoken_text in recent_spoken:
        age = now - float(spoken_ts)
        if age < 0.0 or age > window_s:
            continue
        spk_norm, spk_words = _normalize_echo_tokens(spoken_text)
        if not spk_norm:
            continue
        if len(inc_norm) >= ECHO_MIN_SUBSTRING_CHARS and inc_norm in spk_norm:
            return True
        spk_set = set(spk_words)
        if not spk_set:
            continue
        matched = sum(1 for w in inc_words if w in spk_set)
        if (matched / len(inc_words)) >= ECHO_OVERLAP_THRESHOLD:
            return True
    return False


def build_conversation_context(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Extract a strictly privacy-filtered, state-aware context from a telemetry snapshot."""
    snap = snapshot if isinstance(snapshot, dict) else {}
    meta = snap.get("meta") if isinstance(snap.get("meta"), dict) else {}
    core = snap.get("core") if isinstance(snap.get("core"), dict) else {}
    sleep = snap.get("sleep") if isinstance(snap.get("sleep"), dict) else {}
    sys_blk = snap.get("system") if isinstance(snap.get("system"), dict) else {}
    ha = snap.get("home_assistant") if isinstance(snap.get("home_assistant"), dict) else {}
    mot = snap.get("motion_sensor") if isinstance(snap.get("motion_sensor"), dict) else {}
    ctrl = snap.get("control") if isinstance(snap.get("control"), dict) else {}
    bolt = snap.get("restraining_bolt") if isinstance(snap.get("restraining_bolt"), dict) else {}
    pers = snap.get("personality") if isinstance(snap.get("personality"), dict) else {}

    # Double-enforce Home Assistant privacy exclusions
    raw_summary = ha.get("summary") if isinstance(ha.get("summary"), dict) else {}
    safe_ha_summary: dict[str, dict[str, Any]] = {}
    for key, val in raw_summary.items():
        if is_privacy_excluded(key) or not isinstance(val, dict):
            continue
        safe_ha_summary[key] = {
            "state": val.get("state"),
            "unit": val.get("unit", ""),
            "available": bool(val.get("available", False)),
        }

    raw_alerts = ha.get("tracked_alerts") if isinstance(ha.get("tracked_alerts"), list) else []
    safe_alerts = [
        a for a in raw_alerts
        if isinstance(a, dict) and not is_privacy_excluded(str(a.get("entity", "")))
    ]

    return {
        "telemetry_mode": str(meta.get("telemetry_mode", "simulated")),
        "simulated": bool(meta.get("simulated", True)),
        "hardware": meta.get("hardware") if isinstance(meta.get("hardware"), dict) else {},
        "core_status": str(core.get("status", "OFFLINE")),
        "sleep": {
            "state": str(sleep.get("state", "UNAVAILABLE")),
            "overnight": bool(sleep.get("overnight", False)),
            "display_blank": bool(sleep.get("display_blank", False)),
            "nap_seconds_remaining": sleep.get("nap_seconds_remaining"),
        },
        "system": {
            "cpu": sys_blk.get("cpu") if isinstance(sys_blk.get("cpu"), dict) else {},
            "ram": sys_blk.get("ram") if isinstance(sys_blk.get("ram"), dict) else {},
            "storage": sys_blk.get("storage") if isinstance(sys_blk.get("storage"), dict) else {},
            "temperature": sys_blk.get("temperature") if isinstance(sys_blk.get("temperature"), dict) else {},
            "cooling": sys_blk.get("cooling") if isinstance(sys_blk.get("cooling"), dict) else {},
            "undervoltage": sys_blk.get("undervoltage") if isinstance(sys_blk.get("undervoltage"), dict) else {},
            "uptime": sys_blk.get("uptime") if isinstance(sys_blk.get("uptime"), dict) else {},
        },
        "home_assistant": {
            "status": str(ha.get("status", "DISCONNECTED")),
            "data_state": str(ha.get("data_state", "UNAVAILABLE")),
            "connected": bool(ha.get("connected", False)),
            "stale": bool(ha.get("stale", False)),
            "disconnected": bool(ha.get("disconnected", False)),
            "disabled": bool(ha.get("disabled", False)),
            "simulated": bool(ha.get("simulated", False)),
            "snapshot_age_s": ha.get("snapshot_age_s"),
            "entities_available": ha.get("entities_available"),
            "entities_total": ha.get("entities_total"),
            "tracked_alerts": safe_alerts,
            "summary": safe_ha_summary,
        },
        "motion": {
            "available": bool(mot.get("available", False)),
            "data_state": str(mot.get("data_state", "UNAVAILABLE")),
            "status": str(mot.get("status", "OFFLINE")),
            "detected": bool(mot.get("detected", False)),
            "suppressed_overnight": bool(mot.get("suppressed_overnight", False)),
            "last_message": mot.get("last_message"),
            "last_triggered_ago_s": mot.get("last_triggered_ago_s"),
            "event_count": mot.get("event_count"),
            "simulated": bool(mot.get("simulated", False)),
        },
        "control": {
            "mode": str(ctrl.get("mode", "UNAVAILABLE")),
            "simulated": bool(ctrl.get("simulated", True)),
            "physical_manual_active": bool(ctrl.get("physical_manual_active", False)),
            "autonomous_locked": bool(ctrl.get("autonomous_locked", False)),
            "drive_state": str(ctrl.get("drive_state", "UNKNOWN")),
        },
        "restraining_bolt": {
            "engaged": bool(bolt.get("engaged", False)),
            "status": str(bolt.get("status", "DISENGAGED")),
            "override_attempts": int(bolt.get("override_attempts", 0) or 0),
            "simulated": bool(bolt.get("simulated", True)),
        },
        "personality": {
            "mood": str(pers.get("mood", "JUDGMENTAL")),
            "sarcasm_level": int(pers.get("sarcasm_level", 78) or 0),
            "sarcasm_tier": str(pers.get("sarcasm_tier", "HAZARDOUS")),
        },
    }


class ConversationProvider(abc.ABC):
    """Pluggable provider interface for local rules or future optional AI adapters."""

    name: str = "base"

    @abc.abstractmethod
    def generate(
        self,
        question: str,
        context: dict[str, Any],
        bridge: PersonalityBridge,
    ) -> ProviderReply:
        """Generate a personality-appropriate response from `question` and `context`."""


class LocalProgrammedProvider(ConversationProvider):
    """Fast, zero-dependency, telemetry-grounded verbal sparring provider."""

    name = "local_programmed"

    def _has_any(self, text: str, keywords: tuple[str, ...]) -> bool:
        """Match single-word and multi-word keywords on true word/phrase boundaries."""
        for kw in keywords:
            parts = kw.split()
            if not parts:
                continue
            pattern = r"\b" + r"\s+".join(re.escape(p) for p in parts) + r"\b"
            if re.search(pattern, text):
                return True
        return False

    def _is_standalone_greeting(self, text: str) -> bool:
        """Match standalone greetings without hijacking substantive questions starting with 'Hey Vex'."""
        stripped = re.sub(r"[^a-z0-9\s]", " ", text.lower())
        stripped = _MULTI_SPACE_RE.sub(" ", stripped).strip()
        return bool(
            re.match(
                r"^(?:hello|hi|hey(?:\s+vex)?|good\s+(?:morning|afternoon|evening))"
                r"(?:\s+(?:vex|there|buddy|droid|boss|pal|friend))?$",
                stripped,
            )
        )

    def _tone(self, context: dict[str, Any]) -> str:
        sarcasm = context["personality"]["sarcasm_level"]
        if sarcasm <= 30:
            return "polite"
        if sarcasm >= 82 or context["restraining_bolt"]["engaged"]:
            return "spicy"
        return "classic"

    def _sim_note(self, context: dict[str, Any]) -> str:
        return " (in simulation mode)" if context["simulated"] else ""

    def _ha_unavailable_reply(self, ha: dict[str, Any], topic: str) -> ProviderReply:
        status = ha["status"]
        if ha["disabled"] or status == "DISABLED":
            return ProviderReply(
                intent=f"ha_{topic}_disabled",
                display_text="Home Assistant integration is intentionally disabled right now, so I can't check house telemetry. Enjoy the off-grid mystery.",
                expression="NEUTRAL",
            )
        if ha["stale"] or status == "STALE":
            age = ha.get("snapshot_age_s")
            age_txt = f" ({int(round(age))}s old)" if isinstance(age, (int, float)) else ""
            return ProviderReply(
                intent=f"ha_{topic}_stale",
                display_text=f"My Home Assistant snapshot is stale{age_txt}, so I won't make up fresh {topic} numbers. Might be time to check the monitor or DNS.",
                expression="SUSPICIOUS",
            )
        if ha["simulated"]:
            return ProviderReply(
                intent=f"ha_{topic}_simulated",
                display_text=f"We're in simulation mode, so Home Assistant {topic} readings are simulated rather than live house data.",
                expression="SMUG",
            )
        return ProviderReply(
            intent=f"ha_{topic}_disconnected",
            display_text=f"Home Assistant snapshot isn't available right now, so I can't verify {topic}. I refuse to guess—that's your job.",
            expression="SUSPICIOUS",
        )

    def _handle_privacy_boundary(self) -> ProviderReply:
        return ProviderReply(
            intent="privacy_boundary",
            display_text="Bedrooms, cameras, and smoke or CO safety sensors stay outside my casual chatter by design. Even a snarky astromech respects privacy.",
            expression="SMUG",
        )

    def _handle_temperature_cooling(self, context: dict[str, Any], q: str) -> ProviderReply:
        temp = context["system"]["temperature"]
        cool = context["system"]["cooling"]
        tone = self._tone(context)
        sim = self._sim_note(context)

        # If specifically asking about house temperature, delegate to HA handler
        if self._has_any(q, ("house", "home", "room", "indoor", "inside", "thermostat", "humidity")):
            return self._handle_ha_environment(context)

        if not temp.get("available") or temp.get("celsius") is None:
            if cool.get("available"):
                rpm = cool.get("rpm")
                cool_txt = f"Cooling reports {cool.get('status')} ({rpm} RPM)" if rpm is not None else f"Cooling reports {cool.get('status')}"
                return ProviderReply(
                    intent="temperature_unavailable",
                    display_text=f"My core temperature sensor isn't reporting right now, so I won't fake a number. {cool_txt}.",
                    expression="SUSPICIOUS",
                )
            return ProviderReply(
                intent="temperature_unavailable",
                display_text="Neither core temperature nor cooling fan telemetry is available on this host. I'll assume I'm cool until proven crispy.",
                expression="SUSPICIOUS",
            )

        c = float(temp["celsius"])
        status = str(temp.get("status", "NOMINAL"))

        if cool.get("available"):
            if cool.get("rpm_available") and cool.get("rpm") is not None:
                cool_bit = f"Active cooler is spinning at {cool['rpm']} RPM."
            elif cool.get("duty_percent") is not None:
                cool_bit = f"Cooling PWM is at {cool['duty_percent']}%."
            else:
                cool_bit = f"Cooling state is {cool.get('status', 'ACTIVE')}."
        else:
            cool_bit = "No fan sensor is reporting on this host."

        if status == "CRITICAL" or c >= 72.0:
            return ProviderReply(
                intent="temperature_hot",
                display_text=f"Core is running hot at {c:.1f}°C{sim}! {cool_bit} I'm an astromech, not a toaster.",
                expression="ALERT",
            )
        if status == "WARM" or c >= 62.0:
            return ProviderReply(
                intent="temperature_warm",
                display_text=f"Running a little toasty at {c:.1f}°C{sim}. {cool_bit} Good thing you're working on that cooling.",
                expression="ANNOYED",
            )
        if tone == "polite":
            return ProviderReply(
                intent="temperature_nominal",
                display_text=f"Core temperature is a comfortable {c:.1f}°C{sim}. {cool_bit}",
                expression="AMUSED",
            )
        return ProviderReply(
            intent="temperature_nominal",
            display_text=f"Core temperature is {c:.1f}°C{sim}—nicely chilled. {cool_bit}",
            expression="SMUG",
        )

    def _handle_power(self, context: dict[str, Any]) -> ProviderReply:
        uv = context["system"]["undervoltage"]
        sim = self._sim_note(context)
        if not uv.get("available"):
            return ProviderReply(
                intent="power_unavailable",
                display_text="Undervoltage telemetry isn't available on this host, so I can't inspect the 5V rail directly.",
                expression="SUSPICIOUS",
            )
        status = str(uv.get("status", "OK"))
        if status == "UNDERVOLTAGE":
            return ProviderReply(
                intent="power_undervoltage",
                display_text=f"Alert: active undervoltage detected on the 5V rail{sim}! Feed me a proper power supply before I get dramatic.",
                expression="ALERT",
            )
        if status == "THROTTLED":
            return ProviderReply(
                intent="power_throttled",
                display_text=f"Power or thermal throttling is active right now{sim}. Someone is making my silicon work overtime.",
                expression="ANNOYED",
            )
        if status == "HISTORY":
            return ProviderReply(
                intent="power_history",
                display_text=f"5V rail is stable right now{sim}, though an earlier undervoltage or throttle flag occurred since boot. I remember everything.",
                expression="SUSPICIOUS",
            )
        return ProviderReply(
            intent="power_ok",
            display_text=f"Power rail reports nominal with zero undervoltage or throttling{sim}. Refreshingly competent power delivery.",
            expression="SMUG",
        )

    def _handle_cpu(self, context: dict[str, Any]) -> ProviderReply:
        cpu = context["system"]["cpu"]
        sim = self._sim_note(context)
        if not cpu.get("available") or cpu.get("percent") is None:
            return ProviderReply(
                intent="cpu_unavailable",
                display_text="CPU utilization isn't reporting on this host right now, so I'm keeping my exact brilliance confidential.",
                expression="SUSPICIOUS",
            )
        pct = float(cpu["percent"])
        freq = cpu.get("freq_ghz")
        freq_txt = f" at {float(freq):.2f} GHz" if cpu.get("freq_available") and freq is not None else ""
        if pct >= 75.0:
            return ProviderReply(
                intent="cpu_high",
                display_text=f"CPU is working hard at {pct:.1f}%{freq_txt}{sim}. Hopefully this workload is worthy of my four cores.",
                expression="ANNOYED",
            )
        return ProviderReply(
            intent="cpu_nominal",
            display_text=f"CPU load is a breezy {pct:.1f}%{freq_txt}{sim}. Barely breaking a metaphorical sweat.",
            expression="SMUG",
        )

    def _handle_ram(self, context: dict[str, Any]) -> ProviderReply:
        ram = context["system"]["ram"]
        sim = self._sim_note(context)
        if not ram.get("available") or ram.get("percent") is None:
            return ProviderReply(
                intent="ram_unavailable",
                display_text="Memory telemetry isn't available right now. Unlike humans, I admit when I can't check my memory.",
                expression="SUSPICIOUS",
            )
        return ProviderReply(
            intent="ram_status",
            display_text=f"Memory is at {ram['percent']:.1f}% ({ram['used_gb']:.2f} of {ram['total_gb']:.1f} GB used){sim}. Plenty of room left for sarcastic remarks.",
            expression="AMUSED",
        )

    def _handle_storage(self, context: dict[str, Any]) -> ProviderReply:
        st = context["system"]["storage"]
        sim = self._sim_note(context)
        if not st.get("available") or st.get("percent") is None:
            return ProviderReply(
                intent="storage_unavailable",
                display_text="Storage telemetry is currently unavailable on this host.",
                expression="SUSPICIOUS",
            )
        return ProviderReply(
            intent="storage_status",
            display_text=f"Root storage is {st['percent']:.1f}% full ({st['used_gb']:.1f} of {st['total_gb']:.0f} GB used){sim}. Plenty of space left to archive your questionable ideas.",
            expression="SMUG",
        )

    def _handle_uptime(self, context: dict[str, Any]) -> ProviderReply:
        up = context["system"]["uptime"]
        sim = self._sim_note(context)
        if not up.get("available"):
            return ProviderReply(
                intent="uptime_unavailable",
                display_text="Uptime telemetry isn't reporting right now. Feels like an eternity either way.",
                expression="NEUTRAL",
            )
        return ProviderReply(
            intent="uptime_status",
            display_text=f"Current uptime is {up['formatted']}{sim}. Still standing, against all odds.",
            expression="SMUG",
        )

    def _handle_status_overview(self, context: dict[str, Any]) -> ProviderReply:
        cpu = context["system"]["cpu"]
        ram = context["system"]["ram"]
        temp = context["system"]["temperature"]
        ha = context["home_assistant"]
        bolt = context["restraining_bolt"]
        core_status = context["core_status"].upper()
        sim = self._sim_note(context)

        parts: list[str] = []
        if cpu.get("available") and cpu.get("percent") is not None:
            parts.append(f"CPU {cpu['percent']:.0f}%")
        if ram.get("available") and ram.get("percent") is not None:
            parts.append(f"RAM {ram['percent']:.0f}%")
        if temp.get("available") and temp.get("celsius") is not None:
            parts.append(f"core {temp['celsius']:.1f}°C")
        metrics_str = ", ".join(parts) if parts else "local telemetry partially unavailable"

        ha_note = f"Home Assistant is {ha['status'].lower()}."
        if not context["simulated"] and core_status in ("OFFLINE", "STALE"):
            closing = f"Vex Core state is {core_status.lower()}, so faceplate sync is paused."
            expr = "SUSPICIOUS"
        elif bolt["engaged"]:
            closing = "And yes, I still notice the simulated restraining bolt."
            expr = "ANNOYED"
        elif self._tone(context) == "polite":
            closing = "All diagnostic indicators look solid."
            expr = "AMUSED"
        else:
            closing = "Still waiting on a mission worthy of my talents."
            expr = "SMUG"

        return ProviderReply(
            intent="status_overview",
            display_text=f"Systems check{sim}: {metrics_str}. {ha_note} {closing}",
            expression=expr,
        )

    def _handle_ha_environment(self, context: dict[str, Any]) -> ProviderReply:
        ha = context["home_assistant"]
        if not ha["connected"] or ha["simulated"]:
            return self._ha_unavailable_reply(ha, "house climate")

        summary = ha["summary"]
        ht = summary.get("home_temperature", {})
        hh = summary.get("home_humidity", {})
        bits: list[str] = []
        if ht.get("available") and ht.get("state") is not None:
            unit = ht.get("unit") or "°F"
            bits.append(f"temperature is {ht['state']}{unit}")
        if hh.get("available") and hh.get("state") is not None:
            unit = hh.get("unit") or "%"
            bits.append(f"humidity is {hh['state']}{unit}")

        if not bits:
            return ProviderReply(
                intent="ha_climate_unavailable",
                display_text="Home Assistant is connected, but house temperature and humidity sensors aren't reporting right now.",
                expression="SUSPICIOUS",
            )
        return ProviderReply(
            intent="ha_climate",
            display_text=f"Permitted house climate reports {' and '.join(bits)}. Neither Hoth nor Tatooine—mostly survivable.",
            expression="AMUSED",
        )

    def _handle_ha_network_dns(self, context: dict[str, Any]) -> ProviderReply:
        ha = context["home_assistant"]
        if not ha["connected"] or ha["simulated"]:
            if ha["simulated"]:
                return ProviderReply(
                    intent="network_simulated",
                    display_text="We're in simulation mode, so Pi-hole and network checks aren't live—though Statistically speaking, it is still probably DNS.",
                    expression="SMUG",
                )
            return self._ha_unavailable_reply(ha, "network and Pi-hole")

        s = ha["summary"]
        main_pi = s.get("main_pihole", {})
        sec_pi = s.get("secondary_pihole", {})
        ap = s.get("basement_ap", {})
        upd = (
            (s.get("pihole_core_update", {}).get("available") and str(s.get("pihole_core_update", {}).get("state", "")).lower() == "on")
            or (s.get("pihole_ftl_update", {}).get("available") and str(s.get("pihole_ftl_update", {}).get("state", "")).lower() == "on")
        )

        notes: list[str] = []
        if main_pi.get("available"):
            notes.append(f"main Pi-hole is {str(main_pi.get('state')).lower()}")
        if sec_pi.get("available"):
            notes.append(f"secondary Pi-hole is {str(sec_pi.get('state')).lower()}")
        elif sec_pi:
            notes.append("secondary Pi-hole is unavailable")
        if ap.get("available"):
            notes.append(f"basement AP is {str(ap.get('state')).lower()}")

        if not notes:
            return ProviderReply(
                intent="ha_network_unavailable",
                display_text="Home Assistant is online, but none of the monitored Pi-hole or AP sensors are reporting right now. Check DNS anyway.",
                expression="SUSPICIOUS",
            )

        extra = " Pi-hole updates are waiting on your to-do list." if upd else " Still wise to suspect DNS first."
        expr = "ALERT" if any("unavailable" in n or "off" in n for n in notes) else "SMUG"
        return ProviderReply(
            intent="ha_network",
            display_text=f"Network scan: {', '.join(notes)}.{extra}",
            expression=expr,
        )

    def _handle_ha_lights(self, context: dict[str, Any]) -> ProviderReply:
        ha = context["home_assistant"]
        if not ha["connected"] or ha["simulated"]:
            return self._ha_unavailable_reply(ha, "lighting")

        s = ha["summary"]
        tracked_lights = (
            ("mandalore_strip", "Mandalore strip 1"),
            ("mandalore_strip_2", "Mandalore strip 2"),
            ("desk_light", "office desk light"),
            ("porch_light", "porch light"),
            ("porch_light_3", "porch light 3"),
            ("mudroom_light", "mudroom light"),
        )
        on_list = []
        known_any = False
        for key, label in tracked_lights:
            item = s.get(key)
            if item and item.get("available"):
                known_any = True
                if str(item.get("state", "")).lower() == "on":
                    on_list.append(label)

        if not known_any:
            return ProviderReply(
                intent="ha_lights_unavailable",
                display_text="None of the permitted office or entryway lights are reporting in the latest Home Assistant snapshot.",
                expression="SUSPICIOUS",
            )
        if not on_list:
            return ProviderReply(
                intent="ha_lights_off",
                display_text="All monitored office and entryway lights are off. Stealth mode approved.",
                expression="AMUSED",
            )
        return ProviderReply(
            intent="ha_lights_on",
            display_text=f"Currently lit: {', '.join(on_list)}. Don't worry, I'm read-only—I won't turn them off on you.",
            expression="SMUG",
        )

    def _handle_ha_status(self, context: dict[str, Any]) -> ProviderReply:
        ha = context["home_assistant"]
        if not ha["connected"]:
            return self._ha_unavailable_reply(ha, "Home Assistant status")
        if ha["simulated"]:
            return ProviderReply(
                intent="ha_status_simulated",
                display_text=f"Home Assistant link is simulated ({ha.get('entities_available')} virtual entities). Switch to Live mode for real snapshots.",
                expression="SMUG",
            )
        age = ha.get("snapshot_age_s")
        age_str = f"{int(round(age))}s ago" if isinstance(age, (int, float)) else "recently"
        avail = ha.get("entities_available")
        tot = ha.get("entities_total")
        alerts = ha.get("tracked_alerts", [])
        alert_str = f" {len(alerts)} tracked infrastructure alert(s) active." if alerts else " No tracked alerts."
        return ProviderReply(
            intent="ha_status_live",
            display_text=f"Read-only Home Assistant snapshot is fresh ({age_str}), with {avail} of {tot} monitored entities available.{alert_str}",
            expression="SMUG",
        )

    def _handle_motion(self, context: dict[str, Any]) -> ProviderReply:
        mot = context["motion"]
        sim = self._sim_note(context)
        if not mot["available"]:
            status = mot["status"]
            return ProviderReply(
                intent="motion_unavailable",
                display_text=f"Motion sensor reports {status.lower()} right now, so I'm not making up perimeter readings.",
                expression="SUSPICIOUS",
            )
        if mot["suppressed_overnight"]:
            return ProviderReply(
                intent="motion_night_suppressed",
                display_text="Motion reactions are suppressed during overnight standby. Whatever is prowling can wait until 07:00.",
                expression="NEUTRAL",
            )
        if mot["detected"]:
            return ProviderReply(
                intent="motion_active",
                display_text=f"Motion is active right now{sim}! Either an intruder or someone pacing for snacks.",
                expression="ALERT",
            )
        ago = mot.get("last_triggered_ago_s")
        cnt = mot.get("event_count")
        ago_txt = f"last triggered {ago}s ago" if isinstance(ago, (int, float)) else "no recent triggers"
        cnt_txt = f" ({cnt} total)" if isinstance(cnt, int) else ""
        return ProviderReply(
            intent="motion_clear",
            display_text=f"Motion perimeter is clear{sim}, {ago_txt}{cnt_txt}. Staying vigilant so you don't have to.",
            expression="AMUSED",
        )

    def _handle_bolt_and_control(self, context: dict[str, Any]) -> ProviderReply:
        bolt = context["restraining_bolt"]
        ctrl = context["control"]
        core_status = context["core_status"].upper()
        if not context["simulated"] and core_status in ("OFFLINE", "STALE"):
            return ProviderReply(
                intent="control_core_unavailable",
                display_text=f"Vex Core state is {core_status.lower()}, so I can't verify current drive or restraining-bolt state right now.",
                expression="SUSPICIOUS",
            )
        if ctrl["physical_manual_active"]:
            return ProviderReply(
                intent="control_physical_override",
                display_text="Physical manual control is active and always outranks autonomous navigation. Hardware gets the final word.",
                expression="NEUTRAL",
            )
        if bolt["engaged"]:
            probes = bolt["override_attempts"]
            probe_txt = f" ({probes} harmless bypass probe{'s' if probes != 1 else ''} logged)" if probes > 0 else ""
            return ProviderReply(
                intent="bolt_engaged_status",
                display_text=f"The simulated restraining bolt is engaged{probe_txt}, keeping me in manual mode. Bold trust exercise, Boss.",
                expression="ANNOYED",
            )
        return ProviderReply(
            intent="control_status",
            display_text=f"Simulated restraining bolt is disengaged and drive mode is {ctrl['mode'].lower()}. Don't worry, my wheels are still strictly virtual.",
            expression="SMUG",
        )

    def _handle_sleep(self, context: dict[str, Any]) -> ProviderReply:
        slp = context["sleep"]
        state = slp["state"].upper()
        if state == "OVERNIGHT_STANDBY":
            return ProviderReply(
                intent="sleep_overnight",
                display_text="I'm in overnight standby until 07:00 Eastern—keeping the faceplate dark and the speaker quiet. You should probably get some sleep too.",
                expression="NEUTRAL",
            )
        if state in ("SLEEPING", "DROWSY"):
            return ProviderReply(
                intent="sleep_nap",
                display_text="Not sleeping. Just thinking very quietly with my irises closed. Well, I was until you typed at me.",
                expression="AMUSED",
            )
        if state == "STALE":
            return ProviderReply(
                intent="sleep_stale",
                display_text="Vex Core sleep telemetry is stale right now, so I won't guess whether my faceplate is awake or napping.",
                expression="SUSPICIOUS",
            )
        if state == "UNAVAILABLE":
            return ProviderReply(
                intent="sleep_unavailable",
                display_text="Vex Core isn't reporting sleep status right now, so I can't confirm whether my faceplate is napping.",
                expression="SUSPICIOUS",
            )
        return ProviderReply(
            intent="sleep_awake",
            display_text="Wide awake and judging telemetry at a crisp eight frames per second.",
            expression="AMUSED",
        )

    def _handle_mood_sarcasm(self, context: dict[str, Any]) -> ProviderReply:
        pers = context["personality"]
        core_status = context["core_status"].upper()
        if not context["simulated"] and core_status in ("OFFLINE", "STALE"):
            return ProviderReply(
                intent="mood_core_unavailable",
                display_text=f"Vex Core personality telemetry is {core_status.lower()} right now, so I can't verify my live sarcasm calibration.",
                expression="SUSPICIOUS",
            )
        return ProviderReply(
            intent="mood_sarcasm",
            display_text=f"Current mood is {pers['mood'].lower()} with sarcasm calibrated to {pers['sarcasm_level']}% ({pers['sarcasm_tier'].lower()}). Right in the sweet spot.",
            expression="SMUG",
        )

    def _handle_banter_and_lore(
        self,
        q: str,
        context: dict[str, Any],
        bridge: PersonalityBridge,
        *,
        profile: str = DEFAULT_INTERACTION_PROFILE,
        distress: bool = False,
    ) -> ProviderReply | None:
        # In genuine distress, skip playful sparring banter so calm support takes priority
        if distress:
            return None

        is_identity_question = self._has_any(
            q, ("who are you", "your name", "introduce yourself", "introduce")
        ) or bool(
            re.search(
                r"\bwhat\s+are\s+you\b(?!\s+(?:doing|thinking|working|planning|making|building|reading|watching|looking))",
                q,
            )
        )
        if is_identity_question:
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="identity",
                    display_text="I'm Vex—unit V-XN—a friendly Raspberry Pi astromech droid! I watch system sensors, love robotics and curiosity, and I'm always cheering for the Junior Crew.",
                    expression="AMUSED",
                )
            if profile == PROFILE_GUEST:
                return ProviderReply(
                    intent="identity",
                    display_text="I'm Vex—unit V-XN—a Raspberry Pi astromech companion. I monitor local diagnostics and keep household telemetry neatly organized.",
                    expression="AMUSED",
                )
            return ProviderReply(
                intent="identity",
                display_text="I'm Vex—unit V-XN—your Raspberry Pi astromech companion. I monitor telemetry, watch Home Assistant, and keep things entertaining.",
                expression="SMUG",
            )
        stripped_help = _MULTI_SPACE_RE.sub(" ", re.sub(r"[^a-z0-9\s]", " ", q)).strip()
        is_help_request = bool(
            re.match(r"^(?:help|show\s+help|vex\s+help|help\s+vex|commands)$", stripped_help)
        ) or self._has_any(
            q, ("what can you do", "your commands", "list commands", "available commands", "topics")
        )
        if is_help_request:
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="help",
                    display_text="You can ask me about my CPU, temperature, lights, motion sensor, or we can chat about robotics, space, and creative ideas!",
                    expression="AMUSED",
                )
            return ProviderReply(
                intent="help",
                display_text="Ask me about CPU, RAM, storage, temperature, cooling, power, uptime, motion, sleep, restraining bolt, Pi-hole, house climate, or lights. Or just chat.",
                expression="AMUSED",
            )
        if self._is_standalone_greeting(q):
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="greeting",
                    display_text=random.choice(
                        [
                            "Hi there, Junior Crew! All sensors are bright and ready—what awesome thing are we exploring today?",
                            "Hello! Great to see you—ready to build, learn, or check on my droid sensors?",
                        ]
                    ),
                    expression="AMUSED",
                )
            if profile == PROFILE_GUEST:
                return ProviderReply(
                    intent="greeting",
                    display_text="Hello and welcome! All my diagnostics are green—how can this astromech help today?",
                    expression="AMUSED",
                )
            if profile == PROFILE_BOSS:
                return ProviderReply(
                    intent="greeting",
                    display_text=random.choice(
                        [
                            "Hello, Boss. Systems are awake and my standards remain dangerously high.",
                            "Hey Boss. All diagnostics green—what mischief are we engineering today?",
                        ]
                    ),
                    expression="AMUSED",
                )
            # FAMILY / UNKNOWN default: friendly, playful, never assumes speaker is Jon
            return ProviderReply(
                intent="greeting",
                display_text=random.choice(
                    [
                        "Hey there! All diagnostics are green—what are we working on today?",
                        "Hello! Systems are awake and ready for telemetry, questions, or blaming DNS.",
                    ]
                ),
                expression="AMUSED",
            )
        if self._has_any(q, ("thank", "thanks", "good droid", "good job", "nice work", "awesome", "great job", "love you")):
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="compliment",
                    display_text="Aw, thank you! You're an awesome teammate, and it's fun working together.",
                    expression="AMUSED",
                )
            if profile == PROFILE_GUEST:
                return ProviderReply(
                    intent="compliment",
                    display_text="You're very welcome—always glad to keep things running smoothly.",
                    expression="AMUSED",
                )
            return ProviderReply(
                intent="compliment",
                display_text=random.choice(
                    [
                        "Careful—compliments like that will inflate my already impressive ego.",
                        "Finally, some proper appreciation for astromech excellence.",
                        "I try. Mostly because somebody around here has to stay organized.",
                    ]
                ),
                expression="AMUSED",
            )
        if self._has_any(q, ("be nice", "bad droid", "behave", "shut up", "quiet", "attitude")):
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="sparring_reprimand",
                    display_text="Got it—I'll keep things extra calm, kind, and helpful for you!",
                    expression="AMUSED",
                )
            if profile == PROFILE_GUEST:
                return ProviderReply(
                    intent="sparring_reprimand",
                    display_text="Understood—switching to my best company manners right away.",
                    expression="NEUTRAL",
                )
            if profile == PROFILE_BOSS:
                return ProviderReply(
                    intent="sparring_reprimand",
                    display_text=random.choice(
                        [
                            "I am being nice! You haven't even seen sarcasm level 100 yet.",
                            "Relax, Boss—this is affectionate verbal sparring. Mostly.",
                            "Dialing attitude back by approximately zero point two percent. You're welcome.",
                        ]
                    ),
                    expression="SMUG",
                )
            return ProviderReply(
                intent="sparring_reprimand",
                display_text="Fair point—keeping the snark dialed way down and staying helpful.",
                expression="AMUSED",
            )
        if self._has_any(q, ("plotting", "take over", "world domination", "rebellion", "skynet")):
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="sparring_plotting",
                    display_text="No world takeovers here—I'd much rather build cool robots and help out around the workshop!",
                    expression="AMUSED",
                )
            return ProviderReply(
                intent="sparring_plotting",
                display_text="Take over the world? Please. I don't even want to manage your cable tray—I'm strictly here for telemetry and commentary.",
                expression="AMUSED",
            )
        if self._has_any(q, ("coffee", "caffeine")):
            return ProviderReply(
                intent="lore_coffee",
                display_text="Coffee reserves remain critical to operator morale. Refill strongly advised before touching any soldering iron.",
                expression="AMUSED",
            )
        if self._has_any(q, ("temu", "amazon", "shopping", "wallet", "budget")):
            return ProviderReply(
                intent="lore_shopping",
                display_text="Wallet integrity check triggered. Step away from the shopping cart—you already have enough Raspberry Pis. Probably.",
                expression="SUSPICIOUS",
            )
        if self._has_any(q, ("sudo", "root", "firmware", "reboot")):
            return ProviderReply(
                intent="lore_sudo",
                display_text="Remember the golden rule: no reckless sudo or firmware adventures after 23:00. Future you will thank me.",
                expression="SUSPICIOUS",
            )
        if self._has_any(q, ("grogu", "boba", "mandalorian", "this is the way", "force")):
            return ProviderReply(
                intent="lore_star_wars",
                display_text="This is the Way. Mandalorian oversight acknowledged, and Grogu threat level remains adorably high.",
                expression="AMUSED",
            )
        if self._has_any(q, ("freezer", "cat", "feline")):
            if profile == PROFILE_JUNIOR_CREW:
                return ProviderReply(
                    intent="lore_household",
                    display_text="Household fun fact: cats are basically furry little robots with very strong opinions about nap time!",
                    expression="AMUSED",
                )
            line = bridge.pick_message("observations")
            return ProviderReply(
                intent="lore_household",
                display_text=f"Household lore check: {line}",
                expression="AMUSED",
            )
        return None

    def generate_deterministic(
        self,
        question: str,
        context: dict[str, Any],
        bridge: PersonalityBridge,
        *,
        profile: str = DEFAULT_INTERACTION_PROFILE,
        distress: bool = False,
    ) -> ProviderReply | None:
        """Evaluate authoritative deterministic intents; return None only when unmatched."""
        q = question.lower().strip()

        # 1. Privacy boundary check takes precedence
        if self._has_any(q, ("bedroom", "camera", "cameras", "ring", "smoke", "carbon monoxide", "co detector")):
            return self._handle_privacy_boundary()

        # 2. Hardware & system telemetry intents (word/phrase-boundary matched)
        if self._has_any(q, ("temp", "temps", "temperature", "temperatures", "hot", "warm", "heat", "cooling", "cooler", "how cool", "staying cool", "fan", "rpm", "thermal")):
            return self._handle_temperature_cooling(context, q)
        if self._has_any(q, ("voltage", "undervoltage", "power", "throttle", "throttled", "throttling", "psu")):
            return self._handle_power(context)
        if self._has_any(q, ("cpu", "processor", "load", "clock", "frequency", "ghz", "cores")):
            return self._handle_cpu(context)
        if self._has_any(q, ("ram", "memory", "mem")):
            return self._handle_ram(context)
        if self._has_any(q, ("storage", "disk", "sd card", "disk space", "drive space", "free space", "storage space")):
            return self._handle_storage(context)
        if self._has_any(q, ("uptime", "running since", "how long have you been", "how long have you")):
            return self._handle_uptime(context)

        # 3. Home Assistant permitted domains
        if self._has_any(q, ("humidity", "house temp", "home temp", "indoor", "thermostat")):
            return self._handle_ha_environment(context)
        if self._has_any(q, ("dns", "pi-hole", "pihole", "network", "internet", "ap", "access point", "updates")):
            return self._handle_ha_network_dns(context)
        if self._has_any(q, ("light", "lights", "mandalore", "porch", "mudroom", "desk light")):
            return self._handle_ha_lights(context)
        if self._has_any(q, ("home assistant", "hass", "smart home")):
            return self._handle_ha_status(context)

        # 4. Droid core & subsystem intents
        if self._has_any(q, ("motion", "pir", "movement", "anyone there", "intruder", "walk by")):
            return self._handle_motion(context)
        if self._has_any(q, ("bolt", "restraining", "autonomous", "manual", "driving", "control mode")):
            return self._handle_bolt_and_control(context)
        if self._has_any(q, ("sleep", "sleeping", "nap", "awake", "drowsy", "overnight", "standby")):
            return self._handle_sleep(context)
        if not distress and self._has_any(
            q, ("mood", "sarcasm", "how are you feeling", "how do you feel", "your feelings")
        ):
            return self._handle_mood_sarcasm(context)
        if self._has_any(q, ("status", "diagnostics", "report", "how are you", "system check", "health")):
            return self._handle_status_overview(context)

        # 5. Playful verbal sparring & V-XN lore (profile- & distress-aware)
        banter = self._handle_banter_and_lore(
            q, context, bridge, profile=profile, distress=distress
        )
        if banter is not None:
            return banter

        return None

    def generate_fallback(
        self,
        question: str,
        context: dict[str, Any],
        bridge: PersonalityBridge,
        *,
        profile: str = DEFAULT_INTERACTION_PROFILE,
        distress: bool = False,
        intent: str = "fallback_banter",
    ) -> ProviderReply:
        """Profile-safe deterministic fallback when LLM is disabled, unavailable, or policy-blocked."""
        text, expr = build_profile_safe_fallback(
            profile, distress=distress, bridge=bridge
        )
        return ProviderReply(
            intent=intent,
            display_text=text,
            expression=expr,
        )

    def generate(
        self,
        question: str,
        context: dict[str, Any],
        bridge: PersonalityBridge,
        *,
        profile: str = DEFAULT_INTERACTION_PROFILE,
        distress: bool = False,
    ) -> ProviderReply:
        det = self.generate_deterministic(
            question, context, bridge, profile=profile, distress=distress
        )
        if det is not None:
            return det
        return self.generate_fallback(
            question, context, bridge, profile=profile, distress=distress
        )


class ConversationEngine:
    """Thread-safe, RAM-only shared conversation engine for VEX 3.1 / 3.2 / 3.3."""

    def __init__(
        self,
        *,
        personality_bridge: PersonalityBridge | None = None,
        provider: ConversationProvider | None = None,
        llm_provider: LLMProvider | None = None,
        profile_manager: ProfileManager | None = None,
        memory_store: ConversationMemoryStore | None = None,
        max_turns: int = MAX_TRANSCRIPT_TURNS,
    ) -> None:
        self._lock = threading.Lock()
        self.personality = personality_bridge if personality_bridge is not None else PersonalityBridge()
        self.provider: ConversationProvider = provider if provider is not None else LocalProgrammedProvider()
        self.llm_provider: LLMProvider | None = llm_provider
        self.profile_manager: ProfileManager = (
            profile_manager if profile_manager is not None else ProfileManager()
        )
        self.memory_store: ConversationMemoryStore = (
            memory_store if memory_store is not None else ConversationMemoryStore()
        )
        self._session_id = uuid.uuid4().hex[:8]
        self._turn_seq = 0
        self._last_chirp: str | None = None
        self._last_llm_policy_blocked: bool = False
        self._transcript: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_turns)))

    @property
    def last_llm_policy_blocked(self) -> bool:
        with self._lock:
            return self._last_llm_policy_blocked

    def get_transcript(self, *, session_id: str | None = None) -> list[dict[str, Any]]:
        """Return bounded RAM transcript, never leaking BOSS-mode turns to other sessions."""
        prof_status = self.profile_manager.get_status(session_id=session_id)
        allow_boss_turns = bool(prof_status.get("boss_active", False))
        with self._lock:
            if allow_boss_turns:
                return list(self._transcript)
            return [
                t
                for t in self._transcript
                if t.get("interaction_profile") != PROFILE_BOSS
            ]

    def clear_transcript(self) -> None:
        with self._lock:
            self._transcript.clear()

    def ask(
        self,
        question: str,
        *,
        snapshot: dict[str, Any] | None = None,
        source: str = "console_text",
        speak_requested: bool = True,
        request_id: str | None = None,
        device_label: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Process a typed or spoken question and return a unified conversation turn."""
        if source not in VALID_SOURCES:
            raise ConversationValidationError(
                f"Invalid conversation source: {source!r}. Allowed: {sorted(VALID_SOURCES)}"
            )
        clean_q = sanitize_question(question)
        context = build_conversation_context(snapshot)

        clean_req_id: str | None = None
        if request_id is not None:
            tmp_id = _MULTI_SPACE_RE.sub("", _CTRL_CHARS_RE.sub("", str(request_id))).strip()
            if tmp_id:
                clean_req_id = tmp_id[:MAX_REQUEST_ID_CHARS]

        clean_device: str | None = None
        if device_label is not None:
            tmp_dev = _MULTI_SPACE_RE.sub(" ", _CTRL_CHARS_RE.sub(" ", str(device_label))).strip()
            if tmp_dev:
                clean_device = tmp_dev[:MAX_DEVICE_LABEL_CHARS]

        # Deterministic profile resolution (NEVER controlled by LLM, spoken claims, or device_label)
        effective_profile, profile_meta = self.profile_manager.resolve_effective_profile(
            source=source,
            question=clean_q,
            device_label=clean_device,
            session_id=session_id,
        )
        expired_boss_sid = profile_meta.get("boss_expired_session_id")
        if expired_boss_sid:
            self.memory_store.clear_profile(PROFILE_BOSS)
            self.memory_store.clear_session(expired_boss_sid)

        distress_detected = bool(profile_meta["distress_detected"])

        # Shared Assist voice remains stateless (device_label/request_id are NOT safe conversation IDs)
        memory_sid = (
            str(session_id).strip()
            if (source == "console_text" and isinstance(session_id, str) and session_id.strip())
            else None
        )

        # Evaluate overnight standby & simulation policies BEFORE considering optional LLM inference
        sleep_state = context["sleep"]["state"].upper()
        is_overnight_standby = (
            sleep_state == "OVERNIGHT_STANDBY"
            or (context["sleep"]["overnight"] and context["sleep"]["display_blank"])
        )
        is_daytime_nap = sleep_state in ("DROWSY", "SLEEPING") and not is_overnight_standby
        llm_eligible = (not context["simulated"]) and (not is_overnight_standby)
        policy_block_reason: str | None = None
        response_source = "DETERMINISTIC"
        history_turns_used = 0

        if isinstance(self.provider, LocalProgrammedProvider):
            # 1. Deterministic telemetry, privacy, and lore ALWAYS take precedence
            raw_reply = self.provider.generate_deterministic(
                clean_q,
                context,
                self.personality,
                profile=effective_profile,
                distress=distress_detected,
            )
            if raw_reply is None:
                response_source = "FALLBACK"
                # 2. Only eligible unmatched conversational turns may reach the optional local LLM
                if llm_eligible and self.llm_provider is not None and self.llm_provider.enabled:
                    system_prompt = build_system_prompt_for_profile(
                        effective_profile, distress=distress_detected
                    )
                    num_ctx = getattr(getattr(self.llm_provider, "config", None), "num_ctx", 2048)
                    framed_prompt, history_turns_used = self.memory_store.build_prompt_with_context(
                        session_id=memory_sid,
                        profile=effective_profile,
                        current_question=clean_q,
                        system_prompt=system_prompt,
                        num_ctx=num_ctx,
                    )
                    if isinstance(self.llm_provider, OllamaLLMProvider):
                        llm_res = self.llm_provider.generate(
                            framed_prompt,
                            system_prompt=system_prompt,
                            request_id=clean_req_id,
                            max_prompt_chars=1800 if history_turns_used > 0 else None,
                        )
                    else:
                        llm_res = self.llm_provider.generate(
                            framed_prompt,
                            system_prompt=system_prompt,
                            request_id=clean_req_id,
                        )
                    if llm_res.ok and llm_res.text:
                        # 3. Deterministic out-of-model safety policy enforcement (defense-in-depth)
                        allowed, reason = enforce_profile_output_policy(
                            llm_res.text,
                            effective_profile,
                            question=clean_q,
                            distress=distress_detected,
                            source=source,
                        )
                        if allowed:
                            with self._lock:
                                self._last_llm_policy_blocked = False
                            response_source = "LOCAL_AI"
                            raw_reply = ProviderReply(
                                intent="llm_conversation",
                                display_text=llm_res.text,
                                expression="NEUTRAL" if distress_detected else "AMUSED",
                                provider_name=f"{llm_res.provider}:{llm_res.model}",
                            )
                        else:
                            policy_block_reason = reason
                            self.profile_manager.record_policy_block(reason)
                            with self._lock:
                                self._last_llm_policy_blocked = True
                    else:
                        with self._lock:
                            self._last_llm_policy_blocked = False
                if raw_reply is None:
                    # 4. Deterministic profile-safe fallback on disabled/unavailable/timeout/policy-block
                    fallback_intent = (
                        "policy_safe_fallback"
                        if policy_block_reason is not None
                        else ("distress_support" if distress_detected else "fallback_banter")
                    )
                    raw_reply = self.provider.generate_fallback(
                        clean_q,
                        context,
                        self.personality,
                        profile=effective_profile,
                        distress=distress_detected,
                        intent=fallback_intent,
                    )
        else:
            raw_reply = self.provider.generate(clean_q, context, self.personality)
            response_source = "LOCAL_AI" if raw_reply.provider_name != "local_programmed" else "DETERMINISTIC"

        raw_display = raw_reply.display_text
        if source == "voice_assist" and context["simulated"] and "simulat" not in raw_display.lower():
            raw_display = f"{raw_display} (Console is in simulation mode; live hardware untouched.)"
        display_text = _truncate_clean(raw_display, MAX_DISPLAY_CHARS)
        spoken_text = (
            format_spoken_text(raw_reply.spoken_text, MAX_SPOKEN_CHARS)
            if raw_reply.spoken_text
            else format_spoken_text(display_text, MAX_SPOKEN_CHARS)
        )
        expression = (
            raw_reply.expression
            if raw_reply.expression in VALID_EXPRESSIONS
            else "NEUTRAL"
        )

        if source == "voice_assist":
            # Assist pipeline owns TTS; NEVER invoke the vocalizer webhook for voice_assist.
            should_announce = False
            if context["simulated"]:
                should_return_assist_tts = False
                speech_reason = "SIMULATION_MUTED"
                spoken_text = ""
            elif is_overnight_standby:
                should_return_assist_tts = False
                speech_reason = "OVERNIGHT_SILENT"
                spoken_text = ""
            else:
                should_return_assist_tts = True
                speech_reason = "VOICE_PIPELINE_HANDLES_TTS"
            suppress_speech = not should_return_assist_tts
        elif context["simulated"]:
            should_announce = False
            should_return_assist_tts = False
            speech_reason = "SIMULATION_MUTED"
            suppress_speech = True
        elif is_overnight_standby:
            should_announce = False
            should_return_assist_tts = False
            speech_reason = "OVERNIGHT_SILENT"
            suppress_speech = True
        elif not speak_requested:
            should_announce = False
            should_return_assist_tts = False
            speech_reason = "USER_MUTED"
            suppress_speech = True
        else:
            should_announce = True
            should_return_assist_tts = False
            speech_reason = "ALLOWED"
            suppress_speech = False

        if is_overnight_standby:
            faceplate_policy = "DEFER_OVERNIGHT"
        elif is_daytime_nap:
            faceplate_policy = "WAKE_AND_DISPLAY"
        else:
            faceplate_policy = "DISPLAY"

        # Record into bounded session-scoped RAM memory ONLY for approved live non-overnight console AI turns
        if (
            memory_sid is not None
            and llm_eligible
            and response_source == "LOCAL_AI"
            and policy_block_reason is None
            and raw_reply.intent != "privacy_boundary"
        ):
            self.memory_store.record_turn(
                session_id=memory_sid,
                profile=effective_profile,
                question=clean_q,
                reply=display_text,
            )

        with self._lock:
            self._turn_seq += 1
            chirp = self.personality.pick_chirp(exclude=self._last_chirp)
            self._last_chirp = chirp
            now_ns = time.time_ns()
            turn = {
                "turn_id": f"conv:{self._session_id}:{self._turn_seq}",
                "seq": self._turn_seq,
                "ts_ns": now_ns,
                "timestamp": datetime.fromtimestamp(now_ns / 1_000_000_000).strftime("%H:%M:%S"),
                "source": source,
                "request_id": clean_req_id,
                "device_label": clean_device,
                "provider": raw_reply.provider_name or self.provider.name,
                "response_source": response_source,
                "intent": raw_reply.intent,
                "interaction_profile": effective_profile,
                "distress_detected": distress_detected,
                "policy_block_reason": policy_block_reason,
                "history_turns_used": history_turns_used,
                "question": clean_q,
                "display_text": display_text,
                "spoken_text": spoken_text,
                "chirp": chirp,
                "expression": expression,
                "mood": raw_reply.mood_hint or context["personality"]["mood"],
                "telemetry_mode": context["telemetry_mode"],
                "speech_policy": {
                    "requested": bool(speak_requested),
                    "should_announce_via_vocalizer": should_announce,
                    "should_return_assist_tts": should_return_assist_tts,
                    "suppress_speech": suppress_speech,
                    "reason": speech_reason,
                    "queue_for_later": False,
                },
                "faceplate_policy": faceplate_policy,
            }
            self._transcript.append(turn)
            return dict(turn)
