"""VEX 3.2 Phase 1 tests — Shared Voice Engine Policies, Dedupe & Conservative Echo Guard."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VEX2_DIR = REPO_ROOT / "vex2"
for _p in (str(REPO_ROOT), str(VEX2_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core  # noqa: E402
from vex3.conversation import (  # noqa: E402
    ConversationValidationError,
    format_spoken_text,
    is_probable_acoustic_echo,
)
from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.state_bus import StateBus  # noqa: E402
from vex3.vocalizer import RestrictedVocalizer, VocalizerConfig  # noqa: E402


def _make_enabled_webhook_cfg() -> VocalizerConfig:
    return VocalizerConfig(
        enabled=True,
        transport="ha_webhook",
        ha_url="http://127.0.0.1:8123",
        webhook_id="vex32_phase1_webhook_012345",
        preannounce=False,
        timeout_seconds=1.0,
        min_interval_seconds=1.0,
        dedupe_window_seconds=2.0,
        max_per_minute=20,
    )


class TestVex32Phase1VoiceEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        self._orig_night = os.environ.get("VEX_FORCE_NIGHT")
        os.environ["VEX_FORCE_DAY"] = "1"
        os.environ.pop("VEX_FORCE_NIGHT", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.bus = StateBus(self.tmp_path / "run_vex")

        self.ha_status = self.tmp_path / "status.json"
        self.ha_mem = self.tmp_path / "awareness_state.json"
        self.ha_status.write_text(
            json.dumps(
                {
                    "updated": datetime.now(timezone.utc).isoformat(),
                    "total": 6,
                    "available": 6,
                    "entities": {
                        "home_temperature": {"state": "70", "unit": "°F", "available": True},
                        "home_humidity": {"state": "44", "unit": "%", "available": True},
                        "main_pihole": {"state": "on", "unit": "", "available": True},
                        "secondary_pihole": {"state": "on", "unit": "", "available": True},
                        "basement_ap": {"state": "on", "unit": "", "available": True},
                        "bedroom_light": {"state": "on", "unit": "", "available": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.ha_mem.write_text(json.dumps({"tracked": {}, "events": []}), encoding="utf-8")
        self.ha_reader = HomeAssistantReader(
            enabled=True, status_file=self.ha_status, memory_file=self.ha_mem
        )

    def tearDown(self) -> None:
        if self._orig_day is None:
            os.environ.pop("VEX_FORCE_DAY", None)
        else:
            os.environ["VEX_FORCE_DAY"] = self._orig_day
        if self._orig_night is None:
            os.environ.pop("VEX_FORCE_NIGHT", None)
        else:
            os.environ["VEX_FORCE_NIGHT"] = self._orig_night
        self.tmp.cleanup()

    def test_voice_ask_live_shared_transcript_faceplate_sync_and_no_webhook_double_speak(self) -> None:
        webhook_calls: list[dict] = []

        def spy_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            webhook_calls.append(json.loads(body.decode("utf-8")))
            return 200, ""

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.nap_started = 1.0
        vex.nap_end = 120.0
        vex.publish_state(2.0, overnight=False, standby=False, force=True)

        stop = threading.Event()

        def core_tick() -> None:
            t = 3.0
            while not stop.is_set():
                vex.process_commands(t, standby=False)
                vex.publish_state(t, overnight=False, standby=False)
                t += 0.125
                time.sleep(0.02)

        worker = threading.Thread(target=core_tick, daemon=True)
        worker.start()

        voc = RestrictedVocalizer(config=_make_enabled_webhook_cfg(), secret="s", http_sender=spy_sender)
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
            vocalizer=voc,
        )
        try:
            # 1. Spoken query via Assist wakes daytime nap, syncs faceplate, returns spoken_text,
            #    and NEVER triggers the outbound vocalizer webhook!
            code, resp = engine.handle_voice_ask(
                "How is Pi-hole and the network?",
                request_id="va_001",
                device_label="Workshop Echo Dot",
                wait_for_ack_s=0.6,
            )
            self.assertEqual(code, 200)
            self.assertEqual(resp["status"], "OK")
            self.assertFalse(resp["suppress_speech"])
            self.assertEqual(resp["speech_reason"], "VOICE_PIPELINE_HANDLES_TTS")
            self.assertIn("Pi hole", resp["spoken_text"])
            self.assertEqual(resp["speech"]["status"], "VOICE_PIPELINE_HANDLES_TTS")
            self.assertEqual(resp["faceplate_ack"]["status"], "EXECUTED")
            self.assertIsNone(vex.nap_started)
            self.assertEqual(vex.conv_turn_id, resp["turn_id"])
            time.sleep(0.08)
            self.assertEqual(len(webhook_calls), 0, "Voice Assist reply must NEVER trigger vocalizer webhook")

            # 2. Typed query with SPEAK ON shares the exact same bounded transcript & still uses vocalizer!
            code2, resp2 = engine.ask_conversation("What is your CPU load?", speak=True, wait_for_ack_s=0.6)
            self.assertEqual(code2, 200)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and len(webhook_calls) < 1:
                time.sleep(0.02)
            self.assertEqual(len(webhook_calls), 1, "Typed SPEAK ON must still invoke vocalizer webhook")

            snap = engine.get_snapshot()
            turns = snap["conversation"]["recent_turns"]
            self.assertEqual(len(turns), 2)
            self.assertEqual(turns[0]["source"], "voice_assist")
            self.assertEqual(turns[0]["device_label"], "Workshop Echo Dot")
            self.assertEqual(turns[1]["source"], "console_text")
            self.assertEqual(snap["voice_input"]["turns_processed"], 1)
            self.assertEqual(snap["voice_input"]["policy_state"], "READY")

            # Neither spoken nor typed replies leaked into routine System Event Log
            self.assertFalse(
                any(resp["display_text"] in e.get("message", "") for e in snap["events"])
            )
        finally:
            stop.set()
            worker.join(timeout=1.5)
            engine.shutdown()

    def test_overnight_standby_voice_strict_silence_and_dark_faceplate(self) -> None:
        webhook_calls: list[str] = []

        def spy_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            webhook_calls.append(url)
            return 200, ""

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.publish_state(10.0, overnight=True, standby=True, force=True)

        stop = threading.Event()

        def core_tick() -> None:
            t = 11.0
            while not stop.is_set():
                vex.process_commands(t, standby=True)
                vex.publish_state(t, overnight=True, standby=True)
                t += 0.125
                time.sleep(0.02)

        worker = threading.Thread(target=core_tick, daemon=True)
        worker.start()

        voc = RestrictedVocalizer(config=_make_enabled_webhook_cfg(), http_sender=spy_sender)
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
            vocalizer=voc,
        )
        try:
            code, resp = engine.handle_voice_ask(
                "How are your temps?", request_id="va_night_01", wait_for_ack_s=0.6
            )
            self.assertEqual(code, 200)
            self.assertEqual(resp["status"], "OVERNIGHT_SILENT")
            self.assertTrue(resp["suppress_speech"])
            self.assertEqual(resp["spoken_text"], "")
            self.assertEqual(resp["speech_reason"], "OVERNIGHT_SILENT")
            self.assertTrue(resp["display_text"])  # Recorded cleanly in web console
            self.assertEqual(resp["faceplate_ack"]["status"], "DEFERRED_OVERNIGHT")
            self.assertFalse(resp["faceplate_ack"]["displayed"])
            self.assertEqual(resp["speech"]["status"], "SUPPRESSED_OVERNIGHT")
            self.assertFalse(resp["turn"]["speech_policy"]["queue_for_later"])
            self.assertEqual(len(webhook_calls), 0)

            snap = engine.get_snapshot()
            self.assertEqual(snap["voice_input"]["policy_state"], "OVERNIGHT_SILENT")
            self.assertEqual(snap["conversation"]["turn_count"], 1)
            self.assertEqual(snap["conversation"]["recent_turns"][0]["source"], "voice_assist")
        finally:
            stop.set()
            worker.join(timeout=1.5)
            engine.shutdown()

    def test_sim_mode_voice_honest_console_reply_suppressed_speech_and_isolated_hardware(self) -> None:
        webhook_calls: list[str] = []

        def spy_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            webhook_calls.append(url)
            return 200, ""

        voc = RestrictedVocalizer(config=_make_enabled_webhook_cfg(), http_sender=spy_sender)
        engine = VexConsoleEngine(
            initial_mode="simulated",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
            vocalizer=voc,
        )
        try:
            code, resp = engine.handle_voice_ask("Hello Vex", request_id="va_sim_01")
            self.assertEqual(code, 200)
            self.assertEqual(resp["status"], "SIMULATION_MUTED")
            self.assertTrue(resp["suppress_speech"])
            self.assertEqual(resp["spoken_text"], "")
            self.assertEqual(resp["speech_reason"], "SIMULATION_MUTED")
            self.assertIn("simulat", resp["display_text"].lower())
            self.assertEqual(resp["faceplate_ack"]["status"], "SIMULATED")
            self.assertEqual(resp["speech"]["status"], "SKIPPED_SIMULATION")
            self.assertEqual(len(webhook_calls), 0)
            # Zero live StateBus commands created
            self.assertEqual(list(self.bus.commands_dir.glob("*.json")), [])

            snap = engine.get_snapshot()
            self.assertEqual(snap["voice_input"]["policy_state"], "SIMULATED_MUTED")
            self.assertEqual(snap["conversation"]["turn_count"], 1)
        finally:
            engine.shutdown()

    def test_conservative_acoustic_echo_suppression_protects_legitimate_followups(self) -> None:
        now = [100.0]

        def fake_clock() -> float:
            return now[0]

        # Direct unit tests of conservative helper
        recent = [
            (
                98.0,
                "Network scan, main Pi hole is on, secondary Pi hole is on, basement AP is on. Still wise to suspect DNS first.",
            )
        ]
        # Exact/near acoustic pickup -> suppressed
        self.assertTrue(
            is_probable_acoustic_echo(
                "main Pi hole is on secondary Pi hole is on basement AP",
                recent,
                now=100.0,
                window_s=8.0,
            )
        )
        # Legitimate short & topical follow-up questions -> NEVER falsely suppressed!
        for followup in (
            "What about RAM?",
            "How is CPU?",
            "Check temps",
            "Thanks Vex",
            "Is DNS ok?",
            "Check the porch lights please",
            "How is your restraining bolt doing right now?",
        ):
            self.assertFalse(
                is_probable_acoustic_echo(followup, recent, now=100.0, window_s=8.0),
                f"Legitimate follow-up falsely rejected as echo: {followup!r}",
            )

        # End-to-end test inside VexConsoleEngine (both voice->voice and typed->voice echoes)
        voc = RestrictedVocalizer(
            config=_make_enabled_webhook_cfg(),
            http_sender=lambda _u, _h, _b, _t: (200, ""),
            clock=fake_clock,
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
            vocalizer=voc,
            clock=fake_clock,
            echo_guard_seconds=8.0,
            voice_duplicate_seconds=3.0,
        )
        try:
            code1, resp1 = engine.handle_voice_ask("How is Pi-hole and the network?", request_id="va_e1")
            self.assertEqual(code1, 200)
            self.assertEqual(resp1["status"], "OK")
            turns_before = engine.get_snapshot()["conversation"]["turn_count"]

            # 1.5s later: Echo Dot feeds back Vex's own spoken reply -> suppressed cleanly!
            now[0] += 1.5
            code_echo, resp_echo = engine.handle_voice_ask(resp1["spoken_text"], request_id="va_e2")
            self.assertEqual(code_echo, 200)
            self.assertEqual(resp_echo["status"], "ECHO_SUPPRESSED")
            self.assertTrue(resp_echo["suppress_speech"])
            self.assertEqual(resp_echo["spoken_text"], "")
            self.assertEqual(engine.get_snapshot()["conversation"]["turn_count"], turns_before)
            self.assertEqual(engine.get_snapshot()["voice_input"]["echoes_suppressed"], 1)

            # 0.5s later: Operator asks legitimate follow-ups -> ALL succeed!
            for idx, q in enumerate(("What about RAM?", "How is CPU?", "Thanks Vex"), start=3):
                now[0] += 0.5
                c_f, r_f = engine.handle_voice_ask(q, request_id=f"va_e{idx}")
                self.assertEqual(c_f, 200)
                self.assertEqual(r_f["status"], "OK", f"Follow-up rejected: {q}")
                self.assertFalse(r_f["suppress_speech"])

            # Cross-path echo: typed question spoken via vocalizer echoes back into voice input
            now[0] += 10.0
            c_typed, r_typed = engine.ask_conversation("How warm is the house?", speak=True)
            self.assertEqual(c_typed, 200)
            now[0] += 1.0
            c_cross, r_cross = engine.handle_voice_ask(
                r_typed["turn"]["spoken_text"], request_id="va_cross_echo"
            )
            self.assertEqual(c_cross, 200)
            self.assertEqual(r_cross["status"], "ECHO_SUPPRESSED")
            self.assertTrue(r_cross["suppress_speech"])

            # After echo window expires (9s later), text is no longer blocked by echo guard
            now[0] += 9.0
            self.assertFalse(
                is_probable_acoustic_echo(
                    r_typed["turn"]["spoken_text"],
                    engine._recent_spoken,
                    now=now[0],
                    window_s=8.0,
                )
            )
        finally:
            engine.shutdown()

    def test_wake_phrase_scrubbed_from_spoken_text(self) -> None:
        cleaned = format_spoken_text("Hey Vex, systems are nominal. Hey, vex—all clear!")
        self.assertNotIn("hey vex", cleaned.lower())
        self.assertNotIn("hey, vex", cleaned.lower())
        self.assertIn("Vex", cleaned)

    def test_voice_request_id_dedupe_double_trigger_validation_and_rate_limit(self) -> None:
        now = [200.0]

        def fake_clock() -> float:
            return now[0]

        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
            max_voice_per_minute=3,
            voice_duplicate_seconds=3.0,
            clock=fake_clock,
        )
        try:
            # Validation rejects empty / overlong transcripts
            with self.assertRaises(ConversationValidationError):
                engine.handle_voice_ask("   ")
            with self.assertRaises(ConversationValidationError):
                engine.handle_voice_ask("a" * 201)

            # 1st request succeeds
            c1, r1 = engine.handle_voice_ask("How is CPU?", request_id="dup_01")
            self.assertEqual((c1, r1["status"]), (200, "OK"))

            # Exact request_id replay -> DUPLICATE_SUPPRESSED
            c_rep, r_rep = engine.handle_voice_ask("What is RAM?", request_id="dup_01")
            self.assertEqual((c_rep, r_rep["status"]), (200, "DUPLICATE_SUPPRESSED"))
            self.assertTrue(r_rep["suppress_speech"])
            self.assertEqual(r_rep["spoken_text"], "")

            # Identical question within 3.0s -> DUPLICATE_SUPPRESSED
            now[0] += 1.0
            c_dbl, r_dbl = engine.handle_voice_ask("How is CPU?", request_id="dup_02")
            self.assertEqual((c_dbl, r_dbl["status"]), (200, "DUPLICATE_SUPPRESSED"))

            # After 3.0s window -> same question works again!
            now[0] += 3.5
            c2, r2 = engine.handle_voice_ask("How is CPU?", request_id="dup_03")
            self.assertEqual((c2, r2["status"]), (200, "OK"))

            # 3rd unique request succeeds; 4th within 60s hits voice rate limit (HTTP 429)
            now[0] += 1.0
            c3, r3 = engine.handle_voice_ask("Check storage", request_id="dup_04")
            self.assertEqual((c3, r3["status"]), (200, "OK"))

            now[0] += 1.0
            c4, r4 = engine.handle_voice_ask("Check uptime", request_id="dup_05")
            self.assertEqual((c4, r4["status"]), (429, "RATE_LIMITED"))
            self.assertTrue(r4["suppress_speech"])
            self.assertEqual(r4["spoken_text"], "")
        finally:
            engine.shutdown()

    def test_voice_input_when_core_offline_still_returns_truthful_spoken_reply(self) -> None:
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
        )
        try:
            code, resp = engine.handle_voice_ask("What is your CPU load?", request_id="va_offline_01")
            self.assertEqual(code, 200)
            self.assertEqual(resp["status"], "OK")
            self.assertFalse(resp["suppress_speech"])
            self.assertTrue(resp["spoken_text"])
            self.assertEqual(resp["faceplate_ack"]["status"], "CORE_OFFLINE")
            self.assertFalse(resp["faceplate_ack"]["displayed"])
        finally:
            engine.shutdown()


if __name__ == "__main__":
    unittest.main()
