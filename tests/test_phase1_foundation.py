"""Phase 1 unit & regression tests for VEX 3.0 foundation modules.

Verifies:
- vex3/state_bus.py (atomic state writes, staleness detection, validated command
  queue, unique IDs, expiration timestamps, execution acknowledgments, physical
  manual override priority)
- vex3/auth.py (loopback restriction, bearer/header token validation, LAN policy)
- vex3/personality_bridge.py (read-only loading of data/messages_m0_4.json,
  chirp + text composition, mood/sarcasm derivation, additive pools)
- Existing V-XN legacy files & ha_awareness module integrity (no regressions)
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "vex2") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "vex2"))

from vex3.auth import authorize_command_request, is_loopback_address
from vex3.personality_bridge import (
    ADDITIVE_POOLS,
    PersonalityBridge,
    SLEEP_MESSAGE,
    TOUCH_REACTIONS,
    derive_mood,
    sarcasm_tier,
)
from vex3.state_bus import (
    CommandValidationError,
    StateBus,
    build_default_state,
    resolve_effective_control,
    resolve_state_dir,
    validate_command_payload,
)


class TestStateBus(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "vex"
        self.bus = StateBus(self.state_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resolve_state_dir_override_and_env(self) -> None:
        self.assertEqual(resolve_state_dir(self.state_dir), self.state_dir)

    def test_atomic_write_read_and_staleness(self) -> None:
        # Missing state reports OFFLINE
        meta = self.bus.read_state_with_meta()
        self.assertEqual(meta["status"], "OFFLINE")
        self.assertIsNone(self.bus.read_state())

        # Fresh write reports ONLINE
        state = build_default_state()
        state["personality"]["message"] = "OPNsense has not exploded."
        self.bus.write_state(state)

        meta = self.bus.read_state_with_meta(max_age_seconds=5.0)
        self.assertEqual(meta["status"], "ONLINE")
        self.assertEqual(meta["state"]["personality"]["message"], "OPNsense has not exploded.")
        self.assertIsNotNone(self.bus.read_state(max_age_seconds=5.0))

        # Backdate updated_at to simulate a stalled/offline core
        stale_data = json.loads(self.bus.state_file.read_text(encoding="utf-8"))
        stale_data["updated_at"] = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        self.bus.state_file.write_text(json.dumps(stale_data), encoding="utf-8")

        stale_meta = self.bus.read_state_with_meta(max_age_seconds=5.0)
        self.assertEqual(stale_meta["status"], "STALE")
        self.assertIsNone(self.bus.read_state(max_age_seconds=5.0))

        # Corrupt JSON reports OFFLINE cleanly
        self.bus.state_file.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(self.bus.read_state_with_meta()["status"], "OFFLINE")

    def test_command_validation_rules(self) -> None:
        # Valid payloads
        self.assertEqual(validate_command_payload("ping", {}), {})
        self.assertEqual(validate_command_payload("wake", None), {})
        self.assertEqual(
            validate_command_payload("set_control_mode", {"mode": "manual"}),
            {"mode": "MANUAL"},
        )
        self.assertEqual(
            validate_command_payload("toggle_bolt", {"engaged": True}),
            {"engaged": True},
        )
        self.assertEqual(
            validate_command_payload("toggle_bolt", {}),
            {"engaged": None},
        )
        self.assertEqual(
            validate_command_payload("set_sarcasm", {"delta": -10}),
            {"delta": -10},
        )
        self.assertEqual(
            validate_command_payload("set_sarcasm", {"level": 85}),
            {"level": 85},
        )

        # Invalid payloads
        bad_cases = [
            ("reboot_pi", {}),
            ("ping", {"extra": 1}),
            ("set_control_mode", {"mode": "HYPERDRIVE"}),
            ("set_control_mode", {"mode": "MANUAL", "extra": True}),
            ("toggle_bolt", {"engaged": "yes"}),
            ("set_sarcasm", {}),
            ("set_sarcasm", {"delta": 10, "level": 50}),
            ("set_sarcasm", {"delta": 50}),
            ("set_sarcasm", {"delta": True}),
            ("set_sarcasm", {"level": 101}),
            ("set_sarcasm", {"level": -1}),
        ]
        for action, payload in bad_cases:
            with self.subTest(action=action, payload=payload):
                with self.assertRaises(CommandValidationError):
                    validate_command_payload(action, payload)

    def test_command_enqueue_unique_ids_poll_and_ack(self) -> None:
        c1 = self.bus.enqueue_command("ping")
        c2 = self.bus.enqueue_command("toggle_bolt", {"engaged": True}, ttl_seconds=10.0)

        self.assertNotEqual(c1["command_id"], c2["command_id"])
        self.assertIn("expires_at", c1)
        self.assertIn("created_at", c1)

        polled = self.bus.poll_commands()
        self.assertEqual([c["command_id"] for c in polled], [c1["command_id"], c2["command_id"]])
        # Consumed at most once
        self.assertEqual(self.bus.poll_commands(), [])

        # Write execution acknowledgment and retrieve it
        ack = self.bus.acknowledge_command(
            c2["command_id"],
            status="EXECUTED",
            action="toggle_bolt",
            detail="Restraining bolt engaged [SIM]",
            result={"bolt_engaged": True},
        )
        fetched = self.bus.get_command_ack(c2["command_id"])
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["status"], "EXECUTED")
        self.assertEqual(fetched["command_id"], ack["command_id"])
        self.assertTrue(fetched["result"]["bolt_engaged"])

    def test_expired_and_tampered_commands_auto_acknowledged(self) -> None:
        # Enqueue a command and manually backdate its expiry
        cmd = self.bus.enqueue_command("ping", ttl_seconds=5.0)
        cmd_files = list(self.bus.commands_dir.glob("cmd_*.json"))
        self.assertEqual(len(cmd_files), 1)
        data = json.loads(cmd_files[0].read_text(encoding="utf-8"))
        data["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
        cmd_files[0].write_text(json.dumps(data), encoding="utf-8")

        # Also drop a tampered invalid command file
        tampered = self.bus.commands_dir / "cmd_9999999999999999_badcmd.json"
        tampered.write_text(
            json.dumps(
                {
                    "command_id": "badcmd",
                    "action": "shell_exec",
                    "payload": {},
                    "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                }
            ),
            encoding="utf-8",
        )

        # Neither should execute; both should receive automatic EXPIRED / REJECTED acks
        self.assertEqual(self.bus.poll_commands(), [])
        self.assertEqual(self.bus.get_command_ack(cmd["command_id"])["status"], "EXPIRED")
        self.assertEqual(self.bus.get_command_ack("badcmd")["status"], "REJECTED")

    def test_physical_manual_control_priority(self) -> None:
        # Physical manual ALWAYS beats autonomous, independent of web console
        eff = resolve_effective_control(
            requested_mode="AUTONOMOUS",
            bolt_engaged=False,
            physical_manual_active=True,
        )
        self.assertEqual(eff["mode"], "MANUAL")
        self.assertFalse(eff["autonomous"])
        self.assertTrue(eff["manual"])
        self.assertTrue(eff["physical_override_priority"])
        self.assertTrue(eff["physical_manual_active"])
        self.assertFalse(eff["simulated"])

        # Restraining bolt locks autonomous when physical manual is inactive
        bolt = resolve_effective_control(
            requested_mode="AUTONOMOUS",
            bolt_engaged=True,
            physical_manual_active=False,
        )
        self.assertEqual(bolt["mode"], "MANUAL")
        self.assertTrue(bolt["autonomous_locked"])
        self.assertTrue(bolt["simulated"])

        # Normal simulated autonomous
        auto = resolve_effective_control(
            requested_mode="AUTONOMOUS",
            bolt_engaged=False,
            physical_manual_active=False,
        )
        self.assertEqual(auto["mode"], "AUTONOMOUS")
        self.assertTrue(auto["autonomous"])
        self.assertTrue(auto["simulated"])


class TestCommandAuth(unittest.TestCase):
    def test_loopback_detection(self) -> None:
        self.assertTrue(is_loopback_address("127.0.0.1"))
        self.assertTrue(is_loopback_address("::1"))
        self.assertTrue(is_loopback_address("::ffff:127.0.0.1"))
        self.assertFalse(is_loopback_address("192.168.10.50"))
        self.assertFalse(is_loopback_address(None))

    def test_default_loopback_only_and_token_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing_token_file = Path(td) / "no_token"

            # Loopback allowed by default; LAN denied by default
            ok_local, _ = authorize_command_request(
                "127.0.0.1", {}, env={}, token_file=missing_token_file
            )
            self.assertTrue(ok_local)

            ok_lan, _ = authorize_command_request(
                "192.168.10.42", {}, env={}, token_file=missing_token_file
            )
            self.assertFalse(ok_lan)

            # Valid token authorizes LAN via header or Bearer
            env_tok = {"VEX_COMMAND_TOKEN": "secret-astromech-key"}
            ok_hdr, _ = authorize_command_request(
                "192.168.10.42", {"X-Vex-Token": "secret-astromech-key"}, env=env_tok, token_file=missing_token_file
            )
            self.assertTrue(ok_hdr)

            ok_bearer, _ = authorize_command_request(
                "192.168.10.42",
                {"Authorization": "Bearer secret-astromech-key"},
                env=env_tok,
                token_file=missing_token_file,
            )
            self.assertTrue(ok_bearer)

            # Wrong token denied even from loopback
            bad_tok, _ = authorize_command_request(
                "127.0.0.1", {"X-Vex-Token": "wrong"}, env=env_tok, token_file=missing_token_file
            )
            self.assertFalse(bad_tok)

            # Local token enforcement flag
            strict_env = {"VEX_COMMAND_TOKEN": "secret", "VEX_REQUIRE_TOKEN_LOCAL": "true"}
            no_tok_local, _ = authorize_command_request(
                "127.0.0.1", {}, env=strict_env, token_file=missing_token_file
            )
            self.assertFalse(no_tok_local)

            # Explicit LAN opt-in when no token configured
            lan_opt_in, _ = authorize_command_request(
                "192.168.10.42",
                {},
                env={"VEX_ALLOW_LAN_COMMANDS": "true"},
                token_file=missing_token_file,
            )
            self.assertTrue(lan_opt_in)


class TestPersonalityBridge(unittest.TestCase):
    def test_reads_legacy_messages_read_only_and_preserves_chirps(self) -> None:
        bridge = PersonalityBridge()
        self.assertEqual(bridge.source_name, "messages_m0_4")

        for cat in ("startup", "status", "warnings", "observations", "latenight", "priority", "family", "beeps"):
            pool = bridge.get_pool(cat)
            self.assertGreater(len(pool), 0, f"Expected non-empty legacy category: {cat}")

        # Verify chirps & on-screen text composition (preserving Vex 2.0 title style + v1 OLED title helper)
        utterance = bridge.compose_utterance("observations")
        self.assertIn(utterance["message"], bridge.get_pool("observations"))
        self.assertIn(utterance["chirp"], bridge.get_pool("beeps"))
        self.assertEqual(utterance["title"], "VEX // OBSERVATIONS")
        self.assertEqual(bridge.oled_title("observations"), "SCAN")
        self.assertEqual(utterance["source"], "messages_m0_4")

        # Additive restraining bolt pool includes Vex's original priority bolt line
        self.assertIn("Restraining bolt detected. Trust level decreasing!", ADDITIVE_POOLS["bolt_engaged"])
        bolt_utt = bridge.compose_utterance("bolt_engaged")
        self.assertIn(bolt_utt["message"], ADDITIVE_POOLS["bolt_engaged"])
        self.assertIn(bolt_utt["chirp"], bridge.get_pool("beeps"))

        # Preserved Vex 2.0 constants
        self.assertEqual(len(TOUCH_REACTIONS), 3)
        self.assertEqual(SLEEP_MESSAGE, "NOT SLEEPING. JUST THINKING.")

    def test_mood_and_sarcasm_derivation(self) -> None:
        self.assertEqual(sarcasm_tier(10), "NOMINAL")
        self.assertEqual(sarcasm_tier(50), "ELEVATED")
        self.assertEqual(sarcasm_tier(78), "HAZARDOUS")
        self.assertEqual(sarcasm_tier(95), "CRITICAL SASS")

        self.assertEqual(derive_mood(sleep_state="OVERNIGHT_STANDBY"), "OVERNIGHT STANDBY")
        self.assertEqual(derive_mood(sleep_state="SLEEPING"), "SLEEPING")
        self.assertEqual(derive_mood(touch_reaction=3), "OFFENDED")
        self.assertEqual(derive_mood(bolt_engaged=True), "BELLIGERENT")
        self.assertEqual(derive_mood(undervoltage_now=True), "LOW POWER GRUMPY")
        self.assertEqual(derive_mood(temp_c=71.0), "OVERHEATED & GRUMPY")
        self.assertEqual(derive_mood(physical_manual_active=True), "RELUCTANTLY COMPLIANT")


class TestLegacyRegression(unittest.TestCase):
    def test_legacy_personality_files_valid_json(self) -> None:
        for rel in ("data/messages.json", "data/messages_m0_4.json"):
            data = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)
            self.assertIn("startup", data)
            self.assertIn("beeps", data)

    def test_ha_awareness_module_untouched_and_functional(self) -> None:
        import ha_awareness

        self.assertEqual(ha_awareness.get_state({"a": {"available": True, "state": "ON"}}, "a"), "on")
        self.assertIsNone(ha_awareness.get_state({"a": {"available": False, "state": "ON"}}, "a"))


if __name__ == "__main__":
    unittest.main()
