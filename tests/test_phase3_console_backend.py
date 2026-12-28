"""Phase 3 unit & integration tests for VEX 3.0 Diagnostics Console backend.

Verifies:
- Browser-origin (CSRF) protection on command-capable endpoints (vex3/auth.py)
- Read-only Home Assistant reader (DISABLED / DISCONNECTED / STALE / CONNECTED)
  and strict privacy exclusions (bedrooms, cameras, smoke, CO, safety node)
- Simulation mode isolation (cannot modify live hardware or live state bus)
- Live mode authoritative sync with real vex2.Vex core (personality, chirps,
  mood, sleep/overnight standby, ESP32 serial motion without console opening serial)
- Live command enqueueing, expiration, acknowledgments, and offline/stale resilience
- Route guard verification on vex3/app.py
"""

from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "vex2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core
from vex3.auth import authorize_command_request, validate_browser_origin
from vex3.engine import VexConsoleEngine
from vex3.ha_reader import HomeAssistantReader, parse_enable_ha
from vex3.state_bus import CommandValidationError, StateBus


class _MockSerial:
    def __init__(self, payload: bytes = b"") -> None:
        self._buf = bytearray(payload)

    @property
    def in_waiting(self) -> int:
        return len(self._buf)

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._buf[:size])
        del self._buf[:size]
        return chunk

    def close(self) -> None:
        pass


class TestBrowserOriginSecurity(unittest.TestCase):
    def test_cross_origin_browser_requests_blocked(self) -> None:
        # Legitimate same-origin local browser request passes
        ok, _ = validate_browser_origin(
            {
                "Host": "127.0.0.1:5000",
                "Origin": "http://localhost:5000",
                "Sec-Fetch-Site": "same-origin",
            }
        )
        self.assertTrue(ok)

        # Cross-origin Origin header blocked even on loopback with valid token
        allowed, reason = authorize_command_request(
            "127.0.0.1",
            {
                "Host": "127.0.0.1:5000",
                "Origin": "https://evil.example",
                "X-Vex-Token": "valid-secret",
            },
            env={"VEX_COMMAND_TOKEN": "valid-secret"},
        )
        self.assertFalse(allowed)
        self.assertIn("Origin", reason)

        # Null Origin blocked (sandboxed iframe / data URL)
        ok_null, _ = validate_browser_origin({"Host": "127.0.0.1:5000", "Origin": "null"})
        self.assertFalse(ok_null)

        # Cross-site Sec-Fetch-Site blocked
        ok_sfs, _ = validate_browser_origin(
            {"Host": "127.0.0.1:5000", "Sec-Fetch-Site": "cross-site"}
        )
        self.assertFalse(ok_sfs)

        # Cross-origin Referer blocked when Origin omitted
        ok_ref, _ = validate_browser_origin(
            {"Host": "192.168.10.20:5000", "Referer": "http://192.168.10.99:5000/attack"}
        )
        self.assertFalse(ok_ref)

        # Port mismatch blocked
        ok_port, _ = validate_browser_origin(
            {"Host": "localhost:5000", "Origin": "http://localhost:8080"}
        )
        self.assertFalse(ok_port)


class TestHomeAssistantReader(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.status_file = Path(self._tmp.name) / "status.json"
        self.memory_file = Path(self._tmp.name) / "awareness_state.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_snapshot(self, age_seconds: float) -> None:
        updated = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        report = {
            "updated": updated,
            "total": 9,
            "available": 8,
            "entities": {
                "home_temperature": {"state": "71", "unit": "°F", "available": True},
                "main_pihole": {"state": "on", "unit": "", "available": True},
                "secondary_pihole": {"state": None, "unit": "", "available": False},
                # Privacy-excluded entities that MUST never be surfaced
                "bedroom_light": {"state": "on", "unit": "", "available": True},
                "bedroom_motion": {"state": "on", "unit": "", "available": True},
                "bedroom_occupancy": {"state": "on", "unit": "", "available": True},
                "smoke_detector": {"state": "off", "unit": "", "available": True},
                "co_detector": {"state": "off", "unit": "", "available": True},
                "front_camera": {"state": "idle", "unit": "", "available": True},
            },
        }
        self.status_file.write_text(json.dumps(report), encoding="utf-8")
        self.memory_file.write_text(
            json.dumps(
                {
                    "tracked": {
                        "secondary_pihole": {"confirmed": "unavailable"},
                        "bedroom_motion": {"confirmed": "unavailable"},
                    },
                    "events": ["SECONDARY PI-HOLE IS NO LONGER REPORTING"],
                }
            ),
            encoding="utf-8",
        )

    def test_default_enabled_and_all_four_states_plus_privacy(self) -> None:
        self.assertTrue(parse_enable_ha(env={}))
        self.assertFalse(parse_enable_ha(env={"VEX_ENABLE_HA": "false"}))

        # 1. DISABLED (intentionally turned off)
        self._write_snapshot(age_seconds=5)
        r_disabled = HomeAssistantReader(
            enabled=False, status_file=self.status_file, memory_file=self.memory_file
        ).read()
        self.assertEqual(r_disabled["status"], "DISABLED")
        self.assertEqual(r_disabled["data_state"], "DISABLED")
        self.assertTrue(r_disabled["disabled"])
        self.assertEqual(r_disabled["summary"], {})

        # 2. CONNECTED (fresh snapshot) + strict privacy filtering
        r_conn = HomeAssistantReader(
            enabled=True, status_file=self.status_file, memory_file=self.memory_file
        ).read()
        self.assertEqual(r_conn["status"], "CONNECTED")
        self.assertEqual(r_conn["data_state"], "LIVE")
        self.assertTrue(r_conn["connected"])
        self.assertEqual(r_conn["entities_available"], 8)
        self.assertEqual(r_conn["entities_total"], 9)
        self.assertIn("main_pihole", r_conn["summary"])
        self.assertIn("home_temperature", r_conn["summary"])
        for private_key in (
            "bedroom_light",
            "bedroom_motion",
            "bedroom_occupancy",
            "smoke_detector",
            "co_detector",
            "front_camera",
        ):
            self.assertNotIn(private_key, r_conn["summary"])
        # Tracked alerts also exclude private keys
        alert_entities = [a["entity"] for a in r_conn["tracked_alerts"]]
        self.assertIn("secondary_pihole", alert_entities)
        self.assertNotIn("bedroom_motion", alert_entities)

        # 3. STALE (older than 180s)
        self._write_snapshot(age_seconds=260)
        r_stale = HomeAssistantReader(
            enabled=True, status_file=self.status_file, memory_file=self.memory_file
        ).read()
        self.assertEqual(r_stale["status"], "STALE")
        self.assertEqual(r_stale["data_state"], "STALE")
        self.assertTrue(r_stale["stale"])
        self.assertFalse(r_stale["connected"])

        # 4. DISCONNECTED (missing or corrupt snapshot)
        self.status_file.unlink()
        r_disc = HomeAssistantReader(
            enabled=True, status_file=self.status_file, memory_file=self.memory_file
        ).read()
        self.assertEqual(r_disc["status"], "DISCONNECTED")
        self.assertEqual(r_disc["data_state"], "UNAVAILABLE")
        self.assertTrue(r_disc["disconnected"])

        # 5. Side-by-side migration env override (VEX_HA_STATUS_FILE / VEX_HA_MEMORY_FILE)
        self._write_snapshot(age_seconds=10)
        with mock.patch.dict(
            os.environ,
            {
                "VEX_HA_STATUS_FILE": str(self.status_file),
                "VEX_HA_MEMORY_FILE": str(self.memory_file),
            },
        ):
            r_env = HomeAssistantReader(enabled=True).read()
            self.assertEqual(r_env["status"], "CONNECTED")
            self.assertEqual(r_env["entities_available"], 8)


class TestVexConsoleEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name) / "vex_bus"
        self.bus = StateBus(self.state_dir)
        self.ha_status = Path(self._tmp.name) / "status.json"
        self.ha_mem = Path(self._tmp.name) / "awareness_state.json"
        self.ha_reader = HomeAssistantReader(
            enabled=True, status_file=self.ha_status, memory_file=self.ha_mem
        )
        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        os.environ["VEX_FORCE_DAY"] = "1"

    def tearDown(self) -> None:
        if self._orig_day is None:
            os.environ.pop("VEX_FORCE_DAY", None)
        else:
            os.environ["VEX_FORCE_DAY"] = self._orig_day
        self._tmp.cleanup()

    def test_simulation_mode_cannot_modify_live_state_bus(self) -> None:
        engine = VexConsoleEngine(
            initial_mode="simulated",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
        )
        snap = engine.get_snapshot()
        self.assertEqual(snap["meta"]["data_state"], "SIMULATED")
        self.assertEqual(snap["personality"]["data_state"], "SIMULATED")
        self.assertEqual(snap["motion_sensor"]["data_state"], "SIMULATED")

        # Execute every simulated action
        for action, payload in (
            ("ping", {}),
            ("toggle_bolt", {"engaged": True}),
            ("set_control_mode", {"mode": "AUTONOMOUS"}),
            ("set_sarcasm", {"delta": 10}),
        ):
            code, resp = engine.execute_command(action, payload)
            self.assertEqual(code, 200)
            self.assertIn("command_ack", resp)
            self.assertTrue(resp["command_ack"]["simulated"])

        code_m, _ = engine.trigger_sim_motion()
        self.assertEqual(code_m, 200)

        # Live state bus directory must NEVER have been touched by simulation mode!
        self.assertFalse(self.state_dir.exists())

    def test_live_mode_reads_authoritative_vex_core_without_opening_serial(self) -> None:
        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        fake_ser = _MockSerial(b"VEX:Intruder near the soldering iron.\n")
        vex.motion_serial = fake_ser
        vex.read_motion(10.0)
        vex.publish_state(10.0, overnight=False, standby=False, force=True)

        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
        )

        # Ensure diagnostics console NEVER opens serial.Serial
        with mock.patch("serial.Serial", side_effect=AssertionError("Console must not open serial")):
            snap = engine.get_snapshot()

        self.assertEqual(snap["core"]["status"], "ONLINE")
        self.assertEqual(snap["core"]["data_state"], "LIVE")
        self.assertEqual(snap["sleep"]["state"], "AWAKE")
        self.assertEqual(snap["personality"]["data_state"], "LIVE")
        self.assertEqual(snap["personality"]["status_message"], "Intruder near the soldering iron.")
        self.assertEqual(snap["motion_sensor"]["status"], "MOTION DETECTED")
        self.assertEqual(snap["motion_sensor"]["data_state"], "LIVE")
        self.assertTrue(snap["motion_sensor"]["serial_connected"])
        self.assertEqual(snap["motion_sensor"]["event_count"], 1)
        self.assertEqual(snap["control"]["data_state"], "SIMULATED")
        self.assertEqual(snap["restraining_bolt"]["data_state"], "SIMULATED")

        # Simulated motion endpoint must be rejected in LIVE mode
        code_m, resp_m = engine.trigger_sim_motion()
        self.assertEqual(code_m, 409)
        self.assertEqual(resp_m["status"], "LIVE_MODE_READONLY_SENSOR")

        # Live command round-trip: console enqueues toggle_bolt, Vex Core executes and acks
        def _core_worker():
            time.sleep(0.03)
            vex.process_commands(11.0, standby=False)
            vex.publish_state(11.0, overnight=False, standby=False, force=True)

        t = threading.Thread(target=_core_worker)
        t.start()
        code, resp = engine.execute_command("toggle_bolt", {"engaged": True}, wait_for_ack_s=0.5)
        t.join(timeout=2.0)

        self.assertEqual(code, 200)
        self.assertEqual(resp["command_ack"]["status"], "EXECUTED")
        self.assertTrue(resp["restraining_bolt"]["engaged"])
        self.assertEqual(resp["control"]["mode"], "MANUAL")
        self.assertTrue(vex.bolt_engaged)

        # Ack lookup via engine works too
        ack = engine.get_command_ack(resp["command"]["command_id"])
        self.assertIsNotNone(ack)
        self.assertEqual(ack["status"], "EXECUTED")

    def test_live_mode_graceful_degradation_when_core_offline_or_stale(self) -> None:
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_reader,
            stale_seconds=5.0,
        )

        # 1. Vex Core OFFLINE
        snap_off = engine.get_snapshot()
        self.assertEqual(snap_off["core"]["status"], "OFFLINE")
        self.assertEqual(snap_off["motion_sensor"]["status"], "CORE OFFLINE")
        self.assertEqual(snap_off["motion_sensor"]["data_state"], "UNAVAILABLE")
        self.assertEqual(snap_off["sleep"]["state"], "UNAVAILABLE")
        self.assertEqual(snap_off["personality"]["data_state"], "UNAVAILABLE")
        # Local hardware telemetry still live on Linux
        if sys.platform.startswith("linux"):
            self.assertEqual(snap_off["system"]["ram"]["data_state"], "LIVE")

        # Live command fails gracefully with 503 CORE_OFFLINE
        code, err = engine.execute_command("ping", {})
        self.assertEqual(code, 503)
        self.assertEqual(err["status"], "CORE_OFFLINE")

        # 2. Vex Core STALE
        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.publish_state(1.0, False, False, force=True)
        raw = json.loads(self.bus.state_file.read_text(encoding="utf-8"))
        raw["updated_at"] = (datetime.now(timezone.utc) - timedelta(seconds=25)).isoformat()
        self.bus.state_file.write_text(json.dumps(raw), encoding="utf-8")

        snap_stale = engine.get_snapshot()
        self.assertEqual(snap_stale["core"]["status"], "STALE")
        self.assertEqual(snap_stale["core"]["data_state"], "STALE")
        self.assertEqual(snap_stale["motion_sensor"]["status"], "STALE")
        self.assertEqual(snap_stale["sleep"]["data_state"], "STALE")

        # Invalid command payload still rejected before checking core
        with self.assertRaises(CommandValidationError):
            engine.execute_command("rm_rf", {})


class TestAppSecurityContracts(unittest.TestCase):
    def test_all_post_routes_call_command_guard(self) -> None:
        src = (REPO_ROOT / "vex3" / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        post_funcs = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            is_post = False
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    for kw in dec.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                            vals = [
                                elt.value
                                for elt in kw.value.elts
                                if isinstance(elt, ast.Constant)
                            ]
                            if "POST" in vals:
                                is_post = True
            if is_post:
                post_funcs.append(node)
                func_src = ast.get_source_segment(src, node) or ""
                self.assertIn(
                    "_guard_command()",
                    func_src,
                    f"POST endpoint '{node.name}' is missing _guard_command() protection!",
                )
        self.assertGreaterEqual(len(post_funcs), 7)


if __name__ == "__main__":
    unittest.main()
