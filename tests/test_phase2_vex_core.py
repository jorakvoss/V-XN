"""Phase 2 unit & regression tests for VEX Core (vex2/vex2.py) integration.

Verifies:
- Non-blocking shared state publishing and command consumption
- PIR serial motion detection, cooldown, disconnect/reconnect, and overnight suppression
- Touch escalation reactions and daytime nap / overnight standby preservation
- Restraining bolt visual reaction (narrowed irises + sarcastic quip) and overnight deferral
- Remote wake overnight standby compliance vs daytime nap wake
- Physical manual control priority over autonomous commands
- Command replay protection, expiration, malformed commands, and execution acknowledgments
- Fail-safe operation when shared state storage becomes unavailable
- 8 FPS rendering performance budget preservation
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import serial

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "vex2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core
from vex3.state_bus import StateBus


class FakeSerial:
    """In-memory non-blocking serial stream for deterministic PIR motion tests."""

    def __init__(self, chunks: bytes = b"", fail_on_read: bool = False) -> None:
        self._buf = bytearray(chunks)
        self.fail_on_read = fail_on_read
        self.closed = False

    def push(self, payload: bytes) -> None:
        self._buf.extend(payload)

    @property
    def in_waiting(self) -> int:
        if self.fail_on_read:
            raise serial.SerialException("USB device disconnected")
        return len(self._buf)

    def read(self, size: int = 1) -> bytes:
        if self.fail_on_read:
            raise serial.SerialException("USB device disconnected")
        chunk = bytes(self._buf[:size])
        del self._buf[:size]
        return chunk

    def close(self) -> None:
        self.closed = True


class FailingStateBus(StateBus):
    """Simulates a tmpfs / state directory that fails with OSError."""

    def write_state(self, state):
        raise OSError("Read-only file system")

    def poll_commands(self, max_commands=16):
        raise OSError("Input/output error")

    def acknowledge_command(self, *args, **kwargs):
        raise OSError("No space left on device")


class TestPhase2VexCore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "vex"
        self.bus = StateBus(self.state_dir)
        self._orig_night = os.environ.get("VEX_FORCE_NIGHT")
        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        os.environ["VEX_FORCE_DAY"] = "1"
        os.environ.pop("VEX_FORCE_NIGHT", None)
        self.vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)

    def tearDown(self) -> None:
        if self._orig_night is None:
            os.environ.pop("VEX_FORCE_NIGHT", None)
        else:
            os.environ["VEX_FORCE_NIGHT"] = self._orig_night
        if self._orig_day is None:
            os.environ.pop("VEX_FORCE_DAY", None)
        else:
            os.environ["VEX_FORCE_DAY"] = self._orig_day
        self._tmp.cleanup()

    def test_state_publish_schema_and_chirp_preservation(self) -> None:
        ok = self.vex.publish_state(1.0, overnight=False, standby=False, force=True)
        self.assertTrue(ok)

        state = self.bus.read_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["core"]["status"], "ONLINE")
        self.assertEqual(state["sleep"]["state"], "AWAKE")
        self.assertTrue(state["personality"]["message"])
        self.assertTrue(state["personality"]["chirp"])
        self.assertTrue(state["control"]["simulated"])
        self.assertTrue(state["control"]["physical_override_priority"])
        self.assertTrue(state["restraining_bolt"]["simulated"])
        self.assertFalse(state["motion"]["serial_connected"])

    def test_pir_motion_detection_cooldown_disconnect_and_reconnect(self) -> None:
        # 1. Disconnected sensor on startup fails gracefully
        with mock.patch("vex2.serial.Serial", side_effect=serial.SerialException("No such device")):
            self.vex.connect_motion(1.0)
        self.assertIsNone(self.vex.motion_serial)

        # 2. Successful reconnect after retry interval
        fake_ser = FakeSerial(b"NOISE\nVEX:Movement near the workbench.\n")
        with mock.patch("vex2.serial.Serial", return_value=fake_ser):
            self.vex.connect_motion(1.0 + vex_core.MOTION_RETRY_SECONDS + 1.0)
        self.assertIs(self.vex.motion_serial, fake_ser)

        # Put Vex in a daytime nap to confirm daytime motion wakes him
        self.vex.nap_started = 10.0
        self.vex.nap_end = 70.0

        t_hit = 15.0
        self.vex.read_motion(t_hit)
        self.assertEqual(self.vex.motion_message, "Movement near the workbench.")
        self.assertEqual(self.vex.motion_event_count, 1)
        self.assertIsNone(self.vex.nap_started)
        self.assertGreater(self.vex.motion_until, t_hit)

        # 3. Second motion within 30s cooldown is drained and ignored
        fake_ser.push(b"VEX:Ignored during cooldown.\n")
        self.vex.read_motion(t_hit + 5.0)
        self.assertEqual(self.vex.motion_message, "Movement near the workbench.")
        self.assertEqual(self.vex.motion_event_count, 1)

        # 4. After cooldown expires, new motion is accepted
        fake_ser.push(b"VEX:Someone is back for snacks.\n")
        self.vex.read_motion(t_hit + vex_core.MOTION_COOLDOWN_SECONDS + 1.0)
        self.assertEqual(self.vex.motion_message, "Someone is back for snacks.")
        self.assertEqual(self.vex.motion_event_count, 2)

        # 5. Serial disconnect mid-run cleanly closes and schedules reconnect
        fake_ser.fail_on_read = True
        self.vex.read_motion(t_hit + 40.0)
        self.assertIsNone(self.vex.motion_serial)
        self.assertTrue(fake_ser.closed)

        self.vex.publish_state(t_hit + 40.0, False, False, force=True)
        published = self.bus.read_state()
        self.assertFalse(published["motion"]["serial_connected"])
        self.assertEqual(published["motion"]["event_count"], 2)

    def test_overnight_standby_suppresses_motion_wake_and_bolt_visual_reaction(self) -> None:
        os.environ["VEX_FORCE_NIGHT"] = "1"
        os.environ.pop("VEX_FORCE_DAY", None)
        self.assertTrue(self.vex.is_night())

        # Motion must NEVER wake Vex overnight
        fake_ser = FakeSerial(b"VEX:Midnight cat detected.\n")
        self.vex.motion_serial = fake_ser
        self.vex.read_motion(10.0)
        self.assertEqual(self.vex.motion_event_count, 0)
        self.assertTrue(self.vex.motion_suppressed_overnight)

        # Remote wake, ping, and restraining bolt must respect overnight standby
        c_wake = self.bus.enqueue_command("wake")
        c_ping = self.bus.enqueue_command("ping")
        c_bolt = self.bus.enqueue_command("toggle_bolt", {"engaged": True})

        self.vex.process_commands(11.0, standby=True)

        self.assertEqual(self.bus.get_command_ack(c_wake["command_id"])["status"], "DEFERRED_OVERNIGHT")
        self.assertEqual(self.bus.get_command_ack(c_ping["command_id"])["status"], "DEFERRED_OVERNIGHT")
        bolt_ack = self.bus.get_command_ack(c_bolt["command_id"])
        self.assertEqual(bolt_ack["status"], "DEFERRED_OVERNIGHT")
        self.assertTrue(bolt_ack["result"]["visual_reaction_deferred"])
        self.assertTrue(self.vex.bolt_engaged)
        self.assertEqual(self.vex.bolt_reaction_until, 0.0)
        self.assertEqual(self.vex.night_awake_until, 0.0)

        # Physical touch still wakes Vex temporarily for NIGHT_WAKE_SECONDS
        self.vex.touch(12.0)
        self.assertAlmostEqual(self.vex.night_awake_until, 12.0 + vex_core.NIGHT_WAKE_SECONDS)

    def test_daytime_restraining_bolt_reaction_narrowed_irises_and_interlock(self) -> None:
        # Render baseline open-iris frame before engaging bolt
        t = 20.0
        img_before = self.vex.draw(t)
        self.assertEqual(img_before.size, (480, 320))

        # Engage bolt via command queue
        c_bolt = self.bus.enqueue_command("toggle_bolt", {"engaged": True})
        self.vex.process_commands(t, standby=False)

        ack = self.bus.get_command_ack(c_bolt["command_id"])
        self.assertEqual(ack["status"], "EXECUTED")
        self.assertTrue(ack["result"]["bolt_engaged"])
        self.assertTrue(self.vex.bolt_engaged)
        self.assertEqual(self.vex.control_mode, "MANUAL")
        self.assertGreater(self.vex.bolt_reaction_until, t)
        self.assertEqual(self.vex.bolt_reaction_title, "VEX // BOLT ENGAGED")

        # Visual frame must reflect bolt reaction (narrowed irises + title/quip)
        img_bolt = self.vex.draw(t + 0.5)
        self.assertEqual(img_bolt.size, (480, 320))
        self.assertNotEqual(img_before.tobytes(), img_bolt.tobytes())

        # Attempting AUTONOMOUS while bolt engaged is DENIED and increments bypass probes
        c_auto = self.bus.enqueue_command("set_control_mode", {"mode": "AUTONOMOUS"})
        self.vex.process_commands(t + 1.0, standby=False)
        auto_ack = self.bus.get_command_ack(c_auto["command_id"])
        self.assertEqual(auto_ack["status"], "DENIED")
        self.assertEqual(self.vex.bolt_override_attempts, 1)

        # Disengage bolt and switch back to AUTONOMOUS
        c_off = self.bus.enqueue_command("toggle_bolt", {"engaged": False})
        c_auto2 = self.bus.enqueue_command("set_control_mode", {"mode": "AUTONOMOUS"})
        self.vex.process_commands(t + 2.0, standby=False)
        self.assertEqual(self.bus.get_command_ack(c_off["command_id"])["status"], "EXECUTED")
        self.assertEqual(self.bus.get_command_ack(c_auto2["command_id"])["status"], "EXECUTED")
        self.assertEqual(self.vex.control_mode, "AUTONOMOUS")

    def test_physical_manual_override_beats_autonomous_command(self) -> None:
        self.vex.physical_manual_active = True
        c_auto = self.bus.enqueue_command("set_control_mode", {"mode": "AUTONOMOUS"})
        self.vex.process_commands(5.0, standby=False)

        ack = self.bus.get_command_ack(c_auto["command_id"])
        self.assertEqual(ack["status"], "DENIED")
        self.vex.publish_state(5.0, False, False, force=True)
        snap = self.bus.read_state()
        self.assertEqual(snap["control"]["mode"], "MANUAL")
        self.assertEqual(snap["control"]["drive_state"], "PHYSICAL MANUAL OVERRIDE")

    def test_daytime_wake_and_touch_escalation_preserved(self) -> None:
        # Daytime nap interrupted by remote wake command
        self.vex.nap_started = 10.0
        self.vex.nap_end = 70.0
        c_wake = self.bus.enqueue_command("wake")
        self.vex.process_commands(15.0, standby=False)
        self.assertIsNone(self.vex.nap_started)
        self.assertEqual(self.bus.get_command_ack(c_wake["command_id"])["status"], "EXECUTED")

        # Touch escalation: 1 -> 2 -> 3
        self.vex.touch(20.0)
        self.assertEqual(self.vex.reaction, 1)
        self.vex.touch(21.0)
        self.assertEqual(self.vex.reaction, 2)
        self.vex.touch(22.0)
        self.assertEqual(self.vex.reaction, 3)

    def test_replay_protection_expiration_and_malformed_commands(self) -> None:
        # 1. Valid command executed once
        c_sarc = self.bus.enqueue_command("set_sarcasm", {"delta": 10})
        cmd_id = c_sarc["command_id"]
        self.vex.process_commands(5.0, standby=False)
        self.assertEqual(self.vex.sarcasm_level, 88)
        self.assertEqual(self.bus.get_command_ack(cmd_id)["status"], "EXECUTED")

        # 2. Replay the exact same command_id -> must NOT increment sarcasm again!
        replay_file = self.bus.commands_dir / f"cmd_9999999999999991_{cmd_id}.json"
        replay_file.write_text(json.dumps(c_sarc), encoding="utf-8")
        self.vex.process_commands(6.0, standby=False)
        self.assertEqual(self.vex.sarcasm_level, 88)
        self.assertEqual(self.bus.replays_blocked, 1)
        # Original ack remains intact
        self.assertEqual(self.bus.get_command_ack(cmd_id)["status"], "EXECUTED")

        # 3. Expired command -> auto-acked EXPIRED, never executed
        expired_id = "expired_test_cmd_01"
        expired_file = self.bus.commands_dir / f"cmd_9999999999999992_{expired_id}.json"
        expired_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "command_id": expired_id,
                    "action": "set_sarcasm",
                    "payload": {"delta": -20},
                    "created_at": (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(),
                    "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
                }
            ),
            encoding="utf-8",
        )

        # 4. Malformed JSON & disallowed action -> auto-acked REJECTED, never crashes
        malformed_file = self.bus.commands_dir / "cmd_9999999999999993_broken.json"
        malformed_file.write_text("{corrupt json", encoding="utf-8")

        bad_action_id = "bad_action_cmd_01"
        bad_action_file = self.bus.commands_dir / f"cmd_9999999999999994_{bad_action_id}.json"
        bad_action_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "command_id": bad_action_id,
                    "action": "delete_everything",
                    "payload": {},
                    "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                }
            ),
            encoding="utf-8",
        )

        self.vex.process_commands(7.0, standby=False)
        self.assertEqual(self.vex.sarcasm_level, 88)
        self.assertEqual(self.bus.get_command_ack(expired_id)["status"], "EXPIRED")
        self.assertEqual(self.bus.get_command_ack(bad_action_id)["status"], "REJECTED")
        self.assertEqual(self.bus.get_command_ack("cmd_9999999999999993_broken")["status"], "REJECTED")

    def test_unavailable_state_storage_never_blocks_or_crashes_vex(self) -> None:
        broken_bus = FailingStateBus(self.state_dir / "unwritable")
        vex = vex_core.Vex(state_bus=broken_bus, auto_detect_touch=False)

        # None of these may raise when state storage fails
        self.assertFalse(vex.publish_state(1.0, False, False, force=True))
        vex.process_commands(1.5, standby=False)
        vex.touch(2.0)
        vex.update(2.5, overnight=False)
        frame = vex.draw(2.5)
        self.assertEqual(frame.size, (480, 320))

    def test_8fps_animation_frame_budget_preserved(self) -> None:
        # Warm font/layout cache as happens on frame 1
        self.vex.draw(0.0)
        frames = 24
        t0 = time.monotonic()
        for i in range(frames):
            t = 1.0 + i * vex_core.FRAME_DELAY
            self.vex.process_commands(t, standby=False)
            self.vex.update(t, overnight=False)
            img = self.vex.draw(t)
            self.assertEqual(img.size, (480, 320))
            self.vex.publish_state(t, overnight=False, standby=False)
        elapsed = time.monotonic() - t0
        avg_ms = (elapsed / frames) * 1000.0
        # 8 FPS budget is 125ms per frame; drawing + bus overhead must stay far below it
        self.assertLess(avg_ms, 80.0, f"Frame loop too slow: {avg_ms:.2f}ms/frame")


if __name__ == "__main__":
    unittest.main()
