"""VEX 3.1 Phase 1 unit tests for the shared local Conversation Engine."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vex3.conversation import (
    ConversationEngine,
    ConversationProvider,
    ConversationValidationError,
    MAX_TRANSCRIPT_TURNS,
    ProviderReply,
    VALID_EXPRESSIONS,
    build_conversation_context,
    format_spoken_text,
    sanitize_question,
)
from vex3.personality_bridge import PersonalityBridge


def _make_live_snapshot(**overrides: Any) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "meta": {
            "telemetry_mode": "live",
            "simulated": False,
            "hardware": {
                "model": "Raspberry Pi 5 Model B Rev 1.0",
                "os": "Debian GNU/Linux 13 (trixie)",
                "short_tag": "RPI5-4GB // 4C",
            },
        },
        "core": {"status": "ONLINE", "data_state": "LIVE"},
        "sleep": {
            "state": "AWAKE",
            "overnight": False,
            "display_blank": False,
            "nap_seconds_remaining": None,
        },
        "system": {
            "cpu": {"available": True, "percent": 24.5, "freq_ghz": 1.80, "freq_available": True, "core_count": 4},
            "ram": {"available": True, "percent": 41.2, "used_gb": 1.65, "total_gb": 4.0},
            "storage": {"available": True, "percent": 32.0, "used_gb": 20.5, "total_gb": 64.0},
            "temperature": {"available": True, "celsius": 49.3, "status": "NOMINAL"},
            "cooling": {"available": True, "rpm": 2650, "rpm_available": True, "duty_percent": 38, "status": "ACTIVE"},
            "undervoltage": {"available": True, "status": "OK", "detail": "5V rail nominal"},
            "uptime": {"available": True, "formatted": "02d 05h 14m 09s"},
        },
        "home_assistant": {
            "status": "CONNECTED",
            "data_state": "LIVE",
            "connected": True,
            "stale": False,
            "disconnected": False,
            "disabled": False,
            "simulated": False,
            "snapshot_age_s": 18.0,
            "entities_available": 13,
            "entities_total": 14,
            "tracked_alerts": [],
            "summary": {
                "home_temperature": {"state": "71", "unit": "°F", "available": True},
                "home_humidity": {"state": "45", "unit": "%", "available": True},
                "main_pihole": {"state": "on", "unit": "", "available": True},
                "secondary_pihole": {"state": "on", "unit": "", "available": True},
                "basement_ap": {"state": "on", "unit": "", "available": True},
                "mandalore_strip": {"state": "on", "unit": "", "available": True},
                "mandalore_strip_2": {"state": "off", "unit": "", "available": True},
                # Injected private keys to verify defense-in-depth stripping!
                "bedroom_light": {"state": "on", "unit": "", "available": True},
                "bedroom_motion": {"state": "on", "unit": "", "available": True},
                "smoke_detector": {"state": "off", "unit": "", "available": True},
                "co_detector": {"state": "off", "unit": "", "available": True},
                "front_camera": {"state": "idle", "unit": "", "available": True},
            },
        },
        "motion_sensor": {
            "available": True,
            "data_state": "LIVE",
            "status": "CLEAR",
            "detected": False,
            "suppressed_overnight": False,
            "last_triggered_ago_s": 45,
            "event_count": 4,
            "simulated": False,
        },
        "control": {
            "mode": "AUTONOMOUS",
            "simulated": True,
            "physical_manual_active": False,
            "autonomous_locked": False,
            "drive_state": "AUTO-NAV [SIM]",
        },
        "restraining_bolt": {
            "engaged": False,
            "status": "DISENGAGED",
            "override_attempts": 0,
            "simulated": True,
        },
        "personality": {
            "mood": "JUDGMENTAL",
            "sarcasm_level": 78,
            "sarcasm_tier": "HAZARDOUS",
        },
    }
    snap.update(overrides)
    return snap


class _StubCustomProvider(ConversationProvider):
    name = "stub_optional_ai"

    def generate(self, question: str, context: dict[str, Any], bridge: PersonalityBridge) -> ProviderReply:
        return ProviderReply(
            intent="custom_ai",
            display_text=f"Custom provider heard: {question}",
            expression="AMUSED",
            provider_name=self.name,
        )


class TestVex31ConversationPhase1(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = ConversationEngine()

    def test_input_sanitization_and_tts_formatting(self) -> None:
        self.assertEqual(sanitize_question("  How\x00 hot\n are\t you?  "), "How hot are you?")
        with self.assertRaises(ConversationValidationError):
            sanitize_question("   \x00\n ")
        with self.assertRaises(ConversationValidationError):
            sanitize_question(123)
        with self.assertRaises(ConversationValidationError):
            sanitize_question("x" * 201)

        spoken = format_spoken_text("Core is 49.3°C at 1.80 GHz, 41% RAM [SIM] // Pi-hole OK, 2650 RPM.")
        self.assertIn("49.3 degrees Celsius", spoken)
        self.assertIn("1.80 gigahertz", spoken)
        self.assertIn("41 percent", spoken)
        self.assertIn("Pi hole", spoken)
        self.assertIn("R P M", spoken)
        self.assertNotIn("[SIM]", spoken)
        self.assertNotIn("//", spoken)

    def test_context_double_enforces_ha_privacy_exclusions(self) -> None:
        ctx = build_conversation_context(_make_live_snapshot())
        summary = ctx["home_assistant"]["summary"]
        self.assertIn("home_temperature", summary)
        self.assertIn("main_pihole", summary)
        for forbidden in ("bedroom_light", "bedroom_motion", "smoke_detector", "co_detector", "front_camera"):
            self.assertNotIn(forbidden, summary)

        # Direct privacy questions are playfully refused
        for q in ("Is the bedroom light on?", "Check the Ring camera", "Any smoke detector alerts?"):
            turn = self.engine.ask(q, snapshot=_make_live_snapshot())
            self.assertEqual(turn["intent"], "privacy_boundary")
            self.assertIn("privacy", turn["display_text"].lower())

    def test_live_telemetry_grounding_and_zero_fabrication(self) -> None:
        live = _make_live_snapshot()

        t_temp = self.engine.ask("How hot are you right now?", snapshot=live)
        self.assertIn("49.3°C", t_temp["display_text"])
        self.assertIn("2650 RPM", t_temp["display_text"])
        self.assertIn(t_temp["expression"], VALID_EXPRESSIONS)
        self.assertTrue(t_temp["chirp"])

        t_cpu = self.engine.ask("What is your CPU load?", snapshot=live)
        self.assertIn("24.5%", t_cpu["display_text"])
        self.assertIn("1.80 GHz", t_cpu["display_text"])

        t_ram = self.engine.ask("How much RAM are you using?", snapshot=live)
        self.assertIn("1.65", t_ram["display_text"])
        self.assertIn("4.0 GB", t_ram["display_text"])

        t_pwr = self.engine.ask("Any undervoltage or throttling?", snapshot=live)
        self.assertEqual(t_pwr["intent"], "power_ok")

        # Unavailable sensors MUST NEVER fabricate numbers
        unavail = _make_live_snapshot()
        unavail["system"]["temperature"] = {"available": False, "celsius": None, "status": "UNAVAILABLE"}
        unavail["system"]["cooling"] = {"available": False, "rpm": None, "status": "UNAVAILABLE"}
        unavail["system"]["undervoltage"] = {"available": False, "status": "UNAVAILABLE"}
        unavail["system"]["cpu"] = {"available": False, "percent": None}

        t_u_temp = self.engine.ask("What is your temperature?", snapshot=unavail)
        self.assertEqual(t_u_temp["intent"], "temperature_unavailable")
        self.assertNotIn("°C", t_u_temp["display_text"])

        t_u_pwr = self.engine.ask("How is your 5V power rail?", snapshot=unavail)
        self.assertEqual(t_u_pwr["intent"], "power_unavailable")

        t_u_cpu = self.engine.ask("CPU load?", snapshot=unavail)
        self.assertEqual(t_u_cpu["intent"], "cpu_unavailable")

    def test_permitted_home_assistant_states_honest_reporting(self) -> None:
        live = _make_live_snapshot()
        t_clim = self.engine.ask("How warm is the house?", snapshot=live)
        self.assertEqual(t_clim["intent"], "ha_climate")
        self.assertIn("71°F", t_clim["display_text"])
        self.assertIn("45%", t_clim["display_text"])

        t_dns = self.engine.ask("Is it DNS? Check Pi-hole.", snapshot=live)
        self.assertEqual(t_dns["intent"], "ha_network")
        self.assertIn("main Pi-hole is on", t_dns["display_text"])

        t_lights = self.engine.ask("Which lights are on?", snapshot=live)
        self.assertEqual(t_lights["intent"], "ha_lights_on")
        self.assertIn("Mandalore strip 1", t_lights["display_text"])
        self.assertNotIn("bedroom", t_lights["display_text"].lower())

        # Stale / Disabled / Disconnected HA never fabricates values
        for status, flag_key, expected_intent in (
            ("STALE", "stale", "ha_house climate_stale"),
            ("DISABLED", "disabled", "ha_house climate_disabled"),
            ("DISCONNECTED", "disconnected", "ha_house climate_disconnected"),
        ):
            snap = _make_live_snapshot()
            snap["home_assistant"].update(
                {"status": status, "connected": False, "stale": False, "disabled": False, "disconnected": False}
            )
            snap["home_assistant"][flag_key] = True
            snap["home_assistant"]["snapshot_age_s"] = 240.0
            turn = self.engine.ask("What is the house humidity?", snapshot=snap)
            self.assertEqual(turn["intent"], expected_intent)
            self.assertNotIn("45%", turn["display_text"])

    def test_overnight_standby_daytime_nap_sim_and_voice_anti_double_speak(self) -> None:
        # 1. Daytime live typed question with SPEAK ON -> allowed
        live = _make_live_snapshot()
        t_day = self.engine.ask("Hey Vex!", snapshot=live, source="console_text", speak_requested=True)
        self.assertTrue(t_day["speech_policy"]["should_announce_via_vocalizer"])
        self.assertEqual(t_day["speech_policy"]["reason"], "ALLOWED")
        self.assertEqual(t_day["faceplate_policy"], "DISPLAY")

        # 2. Daytime live typed question with SPEAK OFF -> silent
        t_mute = self.engine.ask("Status report", snapshot=live, source="console_text", speak_requested=False)
        self.assertFalse(t_mute["speech_policy"]["should_announce_via_vocalizer"])
        self.assertEqual(t_mute["speech_policy"]["reason"], "USER_MUTED")

        # 3. Daytime nap -> wakes Vex on faceplate
        nap_snap = _make_live_snapshot()
        nap_snap["sleep"]["state"] = "SLEEPING"
        t_nap = self.engine.ask("Are you sleeping?", snapshot=nap_snap, source="console_text", speak_requested=True)
        self.assertEqual(t_nap["faceplate_policy"], "WAKE_AND_DISPLAY")
        self.assertTrue(t_nap["speech_policy"]["should_announce_via_vocalizer"])

        # 4. Overnight standby (00:00–07:00 ET) -> silent web reply, dark faceplate, muted Echo Dot, NEVER queued
        night_snap = _make_live_snapshot()
        night_snap["sleep"] = {"state": "OVERNIGHT_STANDBY", "overnight": True, "display_blank": True}
        t_night = self.engine.ask("What is your temperature?", snapshot=night_snap, source="console_text", speak_requested=True)
        self.assertIn("49.3°C", t_night["display_text"])
        self.assertEqual(t_night["faceplate_policy"], "DEFER_OVERNIGHT")
        self.assertFalse(t_night["speech_policy"]["should_announce_via_vocalizer"])
        self.assertEqual(t_night["speech_policy"]["reason"], "OVERNIGHT_SILENT")
        self.assertFalse(t_night["speech_policy"]["queue_for_later"])

        # 5. Simulation mode -> never triggers real Echo Dot playback
        sim_snap = _make_live_snapshot()
        sim_snap["meta"]["telemetry_mode"] = "simulated"
        sim_snap["meta"]["simulated"] = True
        t_sim = self.engine.ask("Status?", snapshot=sim_snap, source="console_text", speak_requested=True)
        self.assertFalse(t_sim["speech_policy"]["should_announce_via_vocalizer"])
        self.assertEqual(t_sim["speech_policy"]["reason"], "SIMULATION_MUTED")

        # 6. Future Hey Vex voice assistant pipeline -> prevents double-speaking via announce!
        t_voice = self.engine.ask("How hot are you?", snapshot=live, source="voice_assist", speak_requested=True)
        self.assertFalse(t_voice["speech_policy"]["should_announce_via_vocalizer"])
        self.assertEqual(t_voice["speech_policy"]["reason"], "VOICE_PIPELINE_HANDLES_TTS")
        self.assertIn("49.3 degrees Celsius", t_voice["spoken_text"])

    def test_ram_only_bounded_transcript_and_pluggable_provider(self) -> None:
        live = _make_live_snapshot()
        for i in range(MAX_TRANSCRIPT_TURNS + 5):
            self.engine.ask(f"Status check {i}", snapshot=live)
        transcript = self.engine.get_transcript()
        self.assertEqual(len(transcript), MAX_TRANSCRIPT_TURNS)
        self.assertEqual(transcript[0]["question"], "Status check 5")
        self.assertEqual(transcript[-1]["question"], f"Status check {MAX_TRANSCRIPT_TURNS + 4}")
        ids = [t["turn_id"] for t in transcript]
        self.assertEqual(len(ids), len(set(ids)))

        # Pluggable future optional AI provider interface
        custom_engine = ConversationEngine(provider=_StubCustomProvider())
        reply = custom_engine.ask("Test custom provider", snapshot=live)
        self.assertEqual(reply["provider"], "stub_optional_ai")
        self.assertEqual(reply["display_text"], "Custom provider heard: Test custom provider")


if __name__ == "__main__":
    unittest.main()
