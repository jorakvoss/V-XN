"""Phase 5 deployment configuration validation and end-to-end integration tests."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_DIR = REPO_ROOT / "vex3" / "deploy"
for _p in (str(REPO_ROOT), str(REPO_ROOT / "vex2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core
from vex3.engine import VexConsoleEngine
from vex3.ha_reader import HomeAssistantReader
from vex3.state_bus import StateBus


class _E2ESerial:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buf = bytearray()

    def push(self, data: bytes) -> None:
        with self._lock:
            self._buf.extend(data)

    @property
    def in_waiting(self) -> int:
        with self._lock:
            return len(self._buf)

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            chunk = bytes(self._buf[:size])
            del self._buf[:size]
            return chunk

    def close(self) -> None:
        pass


class TestDeploymentTemplates(unittest.TestCase):
    def test_app_defaults_to_localhost_only(self) -> None:
        app_src = (REPO_ROOT / "vex3" / "app.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("VEX_HOST", "127.0.0.1")', app_src)

    def test_systemd_units_isolation_recovery_and_permissions(self) -> None:
        core_unit = (DEPLOY_DIR / "vex-core.service").read_text(encoding="utf-8")
        console_unit = (DEPLOY_DIR / "vex-console.service").read_text(encoding="utf-8")
        tmpfiles = (DEPLOY_DIR / "vex-tmpfiles.conf").read_text(encoding="utf-8")
        ha_svc = (DEPLOY_DIR / "vex-ha-monitor.service").read_text(encoding="utf-8")
        ha_timer = (DEPLOY_DIR / "vex-ha-monitor.timer").read_text(encoding="utf-8")
        kiosk_sh = (DEPLOY_DIR / "start-kiosk-1080p.sh").read_text(encoding="utf-8")
        kiosk_desktop = (DEPLOY_DIR / "vex-kiosk-1080p.desktop").read_text(encoding="utf-8")

        # Separate services with shared tmpfs state directory (0750 + UMask 0027 + Preserve=yes)
        for unit in (core_unit, console_unit):
            self.assertIn("RuntimeDirectory=vex", unit)
            self.assertIn("RuntimeDirectoryMode=0750", unit)
            self.assertIn("RuntimeDirectoryPreserve=yes", unit)
            self.assertIn("UMask=0027", unit)
            self.assertIn("Restart=on-failure", unit)
            self.assertIn('Environment="VEX_STATE_DIR=/run/vex"', unit)

        # Hardware ownership isolation: core owns dialout/input/video; console does NOT own dialout/input
        core_directives = "\n".join(l for l in core_unit.splitlines() if not l.strip().startswith("#"))
        console_directives = "\n".join(l for l in console_unit.splitlines() if not l.strip().startswith("#"))
        self.assertIn("SupplementaryGroups=dialout input video", core_directives)
        self.assertNotIn("dialout", console_directives)
        self.assertNotIn("input", console_directives)

        # Console localhost-only default & live HA enabled
        self.assertIn('Environment="VEX_HOST=127.0.0.1"', console_unit)
        self.assertIn('Environment="VEX_ENABLE_HA=true"', console_unit)
        self.assertIn("Wants=vex-core.service", console_unit)

        # tmpfiles.d secure permissions
        self.assertIn("d /run/vex 0750", tmpfiles)

        # HA monitor preserved
        self.assertIn("vex2/ha_monitor/monitor.py", ha_svc)
        self.assertIn("OnUnitActiveSec=60s", ha_timer)

        # 1920x1080 HP E223 kiosk launcher
        self.assertIn("--window-size=1920,1080", kiosk_sh)
        self.assertIn("127.0.0.1", kiosk_sh)
        self.assertIn("start-kiosk-1080p.sh", kiosk_desktop)


class TestEndToEndVex3Integration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.bus = StateBus(self.tmp_path / "run_vex")
        self.ha_status = self.tmp_path / "status.json"
        self.ha_mem = self.tmp_path / "awareness_state.json"

        self.ha_status.write_text(
            json.dumps(
                {
                    "updated": datetime.now(timezone.utc).isoformat(),
                    "total": 5,
                    "available": 5,
                    "entities": {
                        "main_pihole": {"state": "on", "unit": "", "available": True},
                        "home_temperature": {"state": "71", "unit": "°F", "available": True},
                        "bedroom_motion": {"state": "on", "unit": "", "available": True},
                        "smoke_detector": {"state": "off", "unit": "", "available": True},
                        "co_detector": {"state": "off", "unit": "", "available": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.ha_mem.write_text(json.dumps({"tracked": {}, "events": []}), encoding="utf-8")

        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        self._orig_night = os.environ.get("VEX_FORCE_NIGHT")
        os.environ["VEX_FORCE_DAY"] = "1"
        os.environ.pop("VEX_FORCE_NIGHT", None)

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

    def test_full_live_and_sim_lifecycle_end_to_end(self) -> None:
        ser = _E2ESerial()
        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.motion_serial = ser
        vex.publish_state(1.0, overnight=False, standby=False, force=True)

        ha_reader = HomeAssistantReader(
            enabled=True, status_file=self.ha_status, memory_file=self.ha_mem
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=ha_reader,
            stale_seconds=2.0,
        )

        stop_evt = threading.Event()
        force_standby = threading.Event()

        def _core_thread() -> None:
            t = 2.0
            while not stop_evt.is_set():
                standby = force_standby.is_set()
                overnight = standby
                vex.read_motion(t)
                vex.process_commands(t, standby=standby)
                vex.publish_state(t, overnight=overnight, standby=standby)
                t += 0.05
                time.sleep(0.02)

        worker = threading.Thread(target=_core_thread, daemon=True)
        worker.start()

        try:
            # 1. Baseline live sync + HA privacy check
            snap = engine.get_snapshot()
            self.assertEqual(snap["core"]["status"], "ONLINE")
            self.assertEqual(snap["home_assistant"]["status"], "CONNECTED")
            self.assertIn("main_pihole", snap["home_assistant"]["summary"])
            self.assertNotIn("bedroom_motion", snap["home_assistant"]["summary"])
            self.assertNotIn("smoke_detector", snap["home_assistant"]["summary"])
            self.assertEqual(snap["motion_sensor"]["status"], "CLEAR")

            # 2. Live ESP32 serial motion propagates to console
            ser.push(b"VEX:Workshop motion detected.\n")
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                snap = engine.get_snapshot()
                if snap["motion_sensor"]["detected"]:
                    break
                time.sleep(0.03)
            self.assertTrue(snap["motion_sensor"]["detected"])
            self.assertEqual(snap["personality"]["status_message"], "Workshop motion detected.")
            self.assertEqual(snap["motion_sensor"]["event_count"], 1)

            # 3. Engage restraining bolt via live command -> ACK EXECUTED + narrowed glare state
            code, resp = engine.execute_command("toggle_bolt", {"engaged": True}, wait_for_ack_s=1.0)
            self.assertEqual(code, 200)
            self.assertEqual(resp["command_ack"]["status"], "EXECUTED")
            self.assertTrue(resp["restraining_bolt"]["engaged"])
            self.assertEqual(resp["control"]["mode"], "MANUAL")
            self.assertEqual(resp["personality"]["mood"], "BELLIGERENT")

            # 4. Attempt AUTONOMOUS while bolt engaged -> ACK DENIED + bypass probe incremented
            code_d, resp_d = engine.execute_command(
                "set_control_mode", {"mode": "AUTONOMOUS"}, wait_for_ack_s=1.0
            )
            self.assertEqual(code_d, 200)
            self.assertEqual(resp_d["command_ack"]["status"], "DENIED")
            self.assertGreaterEqual(resp_d["restraining_bolt"]["override_attempts"], 1)

            # 5. Disengage bolt & restore AUTONOMOUS -> both EXECUTED
            c1, r1 = engine.execute_command("toggle_bolt", {"engaged": False}, wait_for_ack_s=1.0)
            c2, r2 = engine.execute_command(
                "set_control_mode", {"mode": "AUTONOMOUS"}, wait_for_ack_s=1.0
            )
            self.assertEqual((c1, r1["command_ack"]["status"]), (200, "EXECUTED"))
            self.assertEqual((c2, r2["command_ack"]["status"]), (200, "EXECUTED"))
            self.assertEqual(r2["control"]["mode"], "AUTONOMOUS")

            # 6. Overnight standby defers remote wake & ping
            force_standby.set()
            time.sleep(0.1)
            cw, rw = engine.execute_command("wake", {}, wait_for_ack_s=1.0)
            cp, rp = engine.execute_command("ping", {}, wait_for_ack_s=1.0)
            self.assertEqual((cw, rw["command_ack"]["status"]), (200, "DEFERRED_OVERNIGHT"))
            self.assertEqual((cp, rp["command_ack"]["status"]), (200, "DEFERRED_OVERNIGHT"))
            force_standby.clear()

            # 7. Switch to SIM mode -> isolated from live Vex Core
            sim_snap = engine.set_telemetry_mode("simulated")
            self.assertEqual(sim_snap["meta"]["telemetry_mode"], "simulated")
            engine.execute_command("toggle_bolt", {"engaged": True})
            self.assertFalse(vex.bolt_engaged)  # Live Vex Core untouched!

            # 8. Switch back to LIVE, stop Vex Core, backdate state -> STALE graceful degradation
            engine.set_telemetry_mode("live")
        finally:
            stop_evt.set()
            worker.join(timeout=2.0)

        raw = json.loads(self.bus.state_file.read_text(encoding="utf-8"))
        raw["updated_at"] = (datetime.now(timezone.utc) - timedelta(seconds=15)).isoformat()
        self.bus.state_file.write_text(json.dumps(raw), encoding="utf-8")

        stale_snap = engine.get_snapshot()
        self.assertEqual(stale_snap["core"]["status"], "STALE")
        code_stale, err_stale = engine.execute_command("ping", {})
        self.assertEqual(code_stale, 503)
        self.assertEqual(err_stale["status"], "CORE_STALE")


if __name__ == "__main__":
    unittest.main()
