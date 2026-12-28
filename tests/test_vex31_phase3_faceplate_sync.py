"""VEX 3.1 Phase 3 unit, pagination, overnight & performance tests for SPI faceplate sync."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "vex2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core
from vex3.state_bus import CommandValidationError, StateBus, validate_command_payload


class TestVex31FaceplateSyncPhase3(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bus = StateBus(Path(self._tmp.name) / "run_vex")
        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        self._orig_night = os.environ.get("VEX_FORCE_NIGHT")
        os.environ["VEX_FORCE_DAY"] = "1"
        os.environ.pop("VEX_FORCE_NIGHT", None)
        self.vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)

    def tearDown(self) -> None:
        if self._orig_day is None:
            os.environ.pop("VEX_FORCE_DAY", None)
        else:
            os.environ["VEX_FORCE_DAY"] = self._orig_day
        if self._orig_night is None:
            os.environ.pop("VEX_FORCE_NIGHT", None)
        else:
            os.environ["VEX_FORCE_NIGHT"] = self._orig_night
        self._tmp.cleanup()

    def test_display_reply_command_validation(self) -> None:
        clean = validate_command_payload(
            "display_reply",
            {
                "turn_id": "conv:abcd1234:1",
                "question": "How hot are you?",
                "reply": "Core temperature is 48.5°C. Nicely chilled.",
                "chirp": "Bwoop.",
                "expression": "smug",
                "source": "console_text",
                "duration_s": 9.0,
            },
        )
        self.assertEqual(clean["expression"], "SMUG")
        self.assertEqual(clean["turn_id"], "conv:abcd1234:1")

        bad_payloads = [
            {"turn_id": "", "question": "hi", "reply": "hello"},
            {"turn_id": "bad id with spaces", "question": "hi", "reply": "hello"},
            {"turn_id": "conv:a:1", "question": "", "reply": "hello"},
            {"turn_id": "conv:a:1", "question": "hi", "reply": ""},
            {"turn_id": "conv:a:1", "question": "hi", "reply": "ok", "expression": "LASER_EYES"},
            {"turn_id": "conv:a:1", "question": "hi", "reply": "ok", "duration_s": 99.0},
            {"turn_id": "conv:a:1", "question": "hi", "reply": "ok", "extra": 1},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(CommandValidationError):
                    validate_command_payload("display_reply", payload)

    def test_turn_id_correlation_nap_wake_and_routine_priority(self) -> None:
        # Put Vex into a daytime nap and queue an imminent routine message
        self.vex.nap_started = 10.0
        self.vex.nap_end = 70.0
        self.vex.next_message = 16.0

        cmd = self.bus.enqueue_command(
            "display_reply",
            {
                "turn_id": "conv:sess01:42",
                "question": "Are you awake?",
                "reply": "Not sleeping. Just thinking very quietly until you typed at me.",
                "chirp": "Wrrp?",
                "expression": "AMUSED",
                "source": "console_text",
                "duration_s": 8.0,
            },
        )
        t = 15.0
        self.vex.process_commands(t, standby=False)

        # Woke from daytime nap and extended next_message past conv_until
        self.assertIsNone(self.vex.nap_started)
        self.assertGreaterEqual(self.vex.next_message, self.vex.conv_until)

        ack = self.bus.get_command_ack(cmd["command_id"])
        self.assertEqual(ack["status"], "EXECUTED")
        self.assertEqual(ack["result"]["turn_id"], "conv:sess01:42")
        self.assertTrue(ack["result"]["displayed"])
        self.assertTrue(ack["result"]["woke_from_nap"])

        # Shared state already synchronized before ack (happens-before)
        state = self.bus.read_state()
        self.assertTrue(state["conversation"]["active"])
        self.assertEqual(state["conversation"]["turn_id"], "conv:sess01:42")
        self.assertEqual(state["conversation"]["expression"], "AMUSED")
        self.assertEqual(state["personality"]["chirp"], "Wrrp?")
        self.assertEqual(state["personality"]["title"], "VEX // RESPONSE")
        self.assertEqual(state["conversation"]["recent_turns"][-1]["turn_id"], "conv:sess01:42")

    def test_overnight_standby_keeps_faceplate_dark(self) -> None:
        os.environ["VEX_FORCE_NIGHT"] = "1"
        os.environ.pop("VEX_FORCE_DAY", None)

        cmd = self.bus.enqueue_command(
            "display_reply",
            {
                "turn_id": "conv:night01:1",
                "question": "What is your temp?",
                "reply": "Core is 44.0°C. Go to sleep, Boss.",
                "chirp": "Bwoop.",
                "expression": "SMUG",
            },
        )
        self.vex.process_commands(20.0, standby=True)

        ack = self.bus.get_command_ack(cmd["command_id"])
        self.assertEqual(ack["status"], "DEFERRED_OVERNIGHT")
        self.assertEqual(ack["result"]["turn_id"], "conv:night01:1")
        self.assertFalse(ack["result"]["displayed"])
        self.assertTrue(ack["result"]["visual_reaction_deferred"])
        self.assertEqual(self.vex.conv_until, 0.0)
        self.assertEqual(self.vex.night_awake_until, 0.0)

    def test_long_reply_pagination_expressions_and_touch_priority(self) -> None:
        long_reply = (
            "Systems check: CPU 22%, RAM 40%, core 48.2°C, active cooler humming at 2400 RPM. "
            "Home Assistant snapshot is fresh with thirteen of fourteen monitored entities online. "
            "Still waiting on a mission worthy of my quad-core processor."
        )
        pages, _ = vex_core.message_layout(long_reply)
        self.assertGreaterEqual(len(pages), 2, "Expected long reply to paginate cleanly into >=2 pages")

        t = 30.0
        cmd = self.bus.enqueue_command(
            "display_reply",
            {
                "turn_id": "conv:long01:9",
                "question": "Full diagnostics report",
                "reply": long_reply,
                "chirp": "Bweep-brrt.",
                "expression": "SUSPICIOUS",
                "duration_s": 8.0,
            },
        )
        self.vex.process_commands(t, standby=False)
        ack = self.bus.get_command_ack(cmd["command_id"])
        self.assertEqual(ack["status"], "EXECUTED")
        self.assertGreaterEqual(ack["result"]["pages"], 2)

        # Render page 1 and page 2 frames -> both valid 480x320 RGB and visibly paginated
        frame_p1 = self.vex.draw(t + 0.2)
        frame_p2 = self.vex.draw(t + 4.5)
        self.assertEqual(frame_p1.size, (480, 320))
        self.assertEqual(frame_p2.size, (480, 320))
        self.assertNotEqual(frame_p1.tobytes(), frame_p2.tobytes())

        # Compare different iris expressions (SUSPICIOUS vs ALERT)
        self.vex.conv_expression = "ALERT"
        frame_alert = self.vex.draw(t + 0.2)
        self.assertNotEqual(frame_p1.tobytes(), frame_alert.tobytes())

        # Physical touch still takes immediate visual priority over conversational reply
        self.vex.touch(t + 1.0)
        state = self.vex.build_shared_state(t + 1.1, overnight=False, standby=False)
        self.assertEqual(state["personality"]["title"], "VEX // STARTLED")

        # Replay of same display_reply command_id is blocked
        replay_file = self.bus.commands_dir / f"cmd_99999999999999999999_000001_{cmd['command_id']}.json"
        replay_file.write_text(json.dumps(cmd), encoding="utf-8")
        prev_turns = len(self.vex._recent_turns)
        self.vex.process_commands(t + 2.0, standby=False)
        self.assertEqual(len(self.vex._recent_turns), prev_turns)
        self.assertEqual(self.bus.replays_blocked, 1)

    def test_8fps_frame_budget_preserved_with_active_conversation(self) -> None:
        cmd = self.bus.enqueue_command(
            "display_reply",
            {
                "turn_id": "conv:perf:1",
                "question": "Status?",
                "reply": "All systems nominal. Core at 48.2°C and sarcasm fully calibrated.",
                "chirp": "Bwoop.",
                "expression": "SMUG",
            },
        )
        self.vex.process_commands(1.0, standby=False)
        self.vex.draw(1.0)  # warm font/layout caches

        frames = 40
        t0 = time.monotonic()
        for i in range(frames):
            t = 1.2 + i * vex_core.FRAME_DELAY
            self.vex.process_commands(t, standby=False)
            self.vex.update(t, overnight=False)
            img = self.vex.draw(t)
            self.assertEqual(img.size, (480, 320))
            self.vex.publish_state(t, overnight=False, standby=False)
        avg_ms = ((time.monotonic() - t0) / frames) * 1000.0
        self.assertLess(avg_ms, 80.0, f"Conversational faceplate loop too slow: {avg_ms:.2f}ms/frame")


if __name__ == "__main__":
    unittest.main()
