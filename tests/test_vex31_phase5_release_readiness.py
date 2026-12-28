"""VEX 3.1 Phase 5 End-to-End, Fault-Isolation, Bounded-RAM & Security Audit Tests."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_DIR = REPO_ROOT / "vex3" / "deploy"
for _p in (str(REPO_ROOT), str(REPO_ROOT / "vex2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core  # noqa: E402
from vex3.conversation import MAX_TRANSCRIPT_TURNS  # noqa: E402
from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.state_bus import MAX_EVENTS, StateBus  # noqa: E402
from vex3.vocalizer import MAX_HISTORY_RECORDS, RestrictedVocalizer, VocalizerConfig  # noqa: E402


class _MockWebhookRecorder:
    """Local loopback mock Home Assistant restricted webhook endpoint."""

    def __init__(self, expected_webhook_id: str, expected_secret: str) -> None:
        self.expected_path = f"/api/webhook/{expected_webhook_id}"
        self.expected_secret = expected_secret
        self.received: list[dict] = []
        self._lock = threading.Lock()
        self.delay_s = 0.0
        self.fail_http_code: int | None = None

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                pass

            def do_POST(self) -> None:
                if parent.delay_s > 0:
                    time.sleep(parent.delay_s)
                if parent.fail_http_code is not None:
                    self.send_response(parent.fail_http_code)
                    self.end_headers()
                    return
                if self.path != parent.expected_path:
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if data.get("secret") != parent.expected_secret:
                    self.send_response(403)
                    self.end_headers()
                    return
                with parent._lock:
                    parent.received.append(data)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _wait_terminal_speech(engine: VexConsoleEngine, req_id: str, timeout_s: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        rec = engine.get_vocalizer_request(req_id)
        if rec is not None:
            last = rec
            if rec.get("status") not in ("QUEUED", "DISPATCHING"):
                return rec
        time.sleep(0.02)
    return last


class TestVex31Phase5ReleaseReadiness(unittest.TestCase):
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
                        "bedroom_light": {"state": "on", "unit": "", "available": True},
                        "smoke_detector": {"state": "off", "unit": "", "available": True},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.ha_mem.write_text(json.dumps({"tracked": {}, "events": []}), encoding="utf-8")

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

    def test_end_to_end_vex31_full_lifecycle(self) -> None:
        webhook_id = "vex31_e2e_webhook_0123456789"
        secret = "vex31_e2e_secret_abcdefghij"
        mock_ha = _MockWebhookRecorder(webhook_id, secret)

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        # Put Vex into a daytime nap to verify intentional question wakes it
        vex.nap_started = 1.0
        vex.nap_end = 120.0
        vex.publish_state(2.0, overnight=False, standby=False, force=True)

        ha_reader = HomeAssistantReader(
            enabled=True, status_file=self.ha_status, memory_file=self.ha_mem
        )
        voc = RestrictedVocalizer(
            config=VocalizerConfig(
                enabled=True,
                transport="ha_webhook",
                ha_url=mock_ha.base_url,
                webhook_id=webhook_id,
                preannounce=False,
                timeout_seconds=2.0,
                min_interval_seconds=1.0,
                dedupe_window_seconds=2.0,
                max_per_minute=20,
            ),
            secret=secret,
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=ha_reader,
            vocalizer=voc,
        )

        stop_evt = threading.Event()
        standby_flag = threading.Event()

        def _core_loop() -> None:
            t = 3.0
            while not stop_evt.is_set():
                stby = standby_flag.is_set()
                vex.process_commands(t, standby=stby)
                vex.publish_state(t, overnight=stby, standby=stby)
                t += 0.125
                time.sleep(0.02)

        worker = threading.Thread(target=_core_loop, daemon=True)
        worker.start()

        try:
            # 1. Daytime nap wake + live HA-grounded Q&A + SPI sync + HA webhook acceptance
            code, resp = engine.ask_conversation(
                "How is Pi-hole doing?", speak=True, wait_for_ack_s=0.6
            )
            self.assertEqual(code, 200)
            self.assertIsNone(vex.nap_started)
            self.assertEqual(resp["faceplate_ack"]["status"], "EXECUTED")
            self.assertEqual(vex.conv_turn_id, resp["turn"]["turn_id"])
            self.assertIn("pi-hole", resp["turn"]["display_text"].lower())

            speech_final = _wait_terminal_speech(engine, resp["speech"]["request_id"])
            self.assertEqual(speech_final["status"], "ACCEPTED_BY_HA")
            self.assertFalse(speech_final["playback_confirmed"])
            self.assertEqual(len(mock_ha.received), 1)
            # Webhook payload strictly carries only message, request_id, secret (no entity/service override)
            self.assertEqual(set(mock_ha.received[0].keys()), {"message", "request_id", "secret"})

            # Conversational reply did NOT duplicate into System Event Log
            snap = engine.get_snapshot()
            self.assertFalse(
                any(resp["turn"]["display_text"] in e.get("message", "") for e in snap["events"])
            )

            # 2. Overnight standby -> silent web reply, dark faceplate, muted Echo Dot (not queued)
            standby_flag.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if engine.get_snapshot()["sleep"]["state"] == "OVERNIGHT_STANDBY":
                    break
                time.sleep(0.03)
            self.assertEqual(engine.get_snapshot()["sleep"]["state"], "OVERNIGHT_STANDBY")

            code_n, resp_n = engine.ask_conversation(
                "How is house climate?", speak=True, wait_for_ack_s=0.6
            )
            self.assertEqual(code_n, 200)
            self.assertEqual(resp_n["faceplate_ack"]["status"], "DEFERRED_OVERNIGHT")
            self.assertFalse(resp_n["faceplate_ack"]["displayed"])
            self.assertEqual(resp_n["speech"]["status"], "SUPPRESSED_OVERNIGHT")
            self.assertEqual(len(mock_ha.received), 1)  # Still 1 — zero overnight webhook calls
            standby_flag.clear()
            time.sleep(0.15)
            # Confirm nothing was queued to replay when morning arrives
            self.assertEqual(len(mock_ha.received), 1)

            # 3. Simulation isolation -> zero live bus writes, zero webhook calls
            engine.set_telemetry_mode("simulated")
            prev_turn = vex.conv_turn_id
            code_s, resp_s = engine.ask_conversation("Tell me your status", speak=True)
            self.assertEqual(code_s, 200)
            self.assertEqual(resp_s["faceplate_ack"]["status"], "SIMULATED")
            self.assertEqual(resp_s["speech"]["status"], "SKIPPED_SIMULATION")
            self.assertEqual(vex.conv_turn_id, prev_turn)
            self.assertEqual(len(mock_ha.received), 1)

            # 4. Event log rollover caps strictly at 100 events and stays chronological
            engine.set_telemetry_mode("live")
            for i in range(130):
                vex._log_event("INFO", "TEST", f"Rollover check #{i}")
            vex.publish_state(99.0, overnight=False, standby=False, force=True)
            snap_roll = engine.get_snapshot()
            self.assertLessEqual(len(snap_roll["events"]), MAX_EVENTS)
            ts_list = [e["ts_ns"] for e in snap_roll["events"]]
            self.assertEqual(ts_list, sorted(ts_list))
        finally:
            stop_evt.set()
            worker.join(timeout=2.0)
            engine.shutdown()
            mock_ha.close()

    def test_speech_and_network_failures_never_block_core_animation_or_text_replies(self) -> None:
        # Grab an unbound loopback port to simulate unreachable HA endpoint
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            dead_port = s.getsockname()[1]

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.publish_state(1.0, overnight=False, standby=False, force=True)

        voc = RestrictedVocalizer(
            config=VocalizerConfig(
                enabled=True,
                transport="ha_webhook",
                ha_url=f"http://127.0.0.1:{dead_port}",
                webhook_id="vex31_dead_webhook_01234567",
                preannounce=False,
                timeout_seconds=1.0,
                min_interval_seconds=1.0,
            ),
            secret="unused-secret",
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=voc,
        )
        try:
            t_req0 = time.monotonic()
            code, resp = engine.ask_conversation("Check CPU load", speak=True, wait_for_ack_s=0.05)
            req_elapsed = time.monotonic() - t_req0
            self.assertEqual(code, 200)
            self.assertTrue(resp["turn"]["display_text"])
            self.assertLess(req_elapsed, 0.5, "Text reply must never block on speech network I/O")

            # Run 32 frames of Vex Core animation while failed speech settles in background
            vex.draw(1.0)  # warm font caches
            t0 = time.monotonic()
            for i in range(32):
                ft = 2.0 + i * vex_core.FRAME_DELAY
                vex.process_commands(ft, standby=False)
                vex.update(ft, overnight=False)
                frame = vex.draw(ft)
                self.assertEqual(frame.size, (480, 320))
                vex.publish_state(ft, overnight=False, standby=False)
            avg_ms = ((time.monotonic() - t0) / 32) * 1000.0
            self.assertLess(avg_ms, 80.0, f"Core 8 FPS animation degraded during speech failure: {avg_ms:.2f}ms")

            final_sp = _wait_terminal_speech(engine, resp["speech"]["request_id"])
            self.assertEqual(final_sp["status"], "UNAVAILABLE")
            self.assertFalse(final_sp["playback_confirmed"])
        finally:
            engine.shutdown()

    def test_bounded_ram_and_zero_persistent_conversation_history(self) -> None:
        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.publish_state(1.0, overnight=False, standby=False, force=True)

        voc = RestrictedVocalizer(config=VocalizerConfig(enabled=False))
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=voc,
            max_conv_per_minute=100,
        )

        # Snapshot existing repo files before running 45 conversational turns
        repo_files_before = {
            str(p.relative_to(REPO_ROOT))
            for p in REPO_ROOT.rglob("*")
            if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts
        }

        try:
            for i in range(45):
                code, _ = engine.ask_conversation(f"status probe {i}", speak=False, wait_for_ack_s=0.0)
                self.assertEqual(code, 200)
                vex.process_commands(2.0 + i * 0.2, standby=False)

            self.assertEqual(len(engine.conversation.get_transcript()), MAX_TRANSCRIPT_TURNS)
            self.assertLessEqual(len(vex._recent_turns), 10)
            self.assertLessEqual(len(engine._turn_meta), MAX_TRANSCRIPT_TURNS * 3)
            self.assertLessEqual(len(voc._records), MAX_HISTORY_RECORDS)
        finally:
            engine.shutdown()

        # Verify ZERO new files (no DB, no transcript file, no log file) created inside repo
        repo_files_after = {
            str(p.relative_to(REPO_ROOT))
            for p in REPO_ROOT.rglob("*")
            if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts
        }
        self.assertEqual(repo_files_before, repo_files_after)

    def test_deployment_templates_and_readme_vex31_readiness(self) -> None:
        ha_yaml = (DEPLOY_DIR / "ha_vocalizer_automation.example.yaml").read_text(encoding="utf-8")
        self.assertIn("stored_traces: 0", ha_yaml)
        self.assertIn("local_only: true", ha_yaml)
        self.assertIn("mode: single", ha_yaml)
        self.assertIn("preannounce: false", ha_yaml)
        self.assertIn("!secret vex_vocalizer_webhook_id", ha_yaml)
        self.assertIn("!secret vex_vocalizer_secret", ha_yaml)

        core_svc = (DEPLOY_DIR / "vex-core.service").read_text(encoding="utf-8")
        console_svc = (DEPLOY_DIR / "vex-console.service").read_text(encoding="utf-8")
        self.assertIn("V-XN-3.1", core_svc)
        self.assertIn("V-XN-3.1", console_svc)
        self.assertIn("Never run more than one vex-core instance", core_svc)
        self.assertIn("VEX_VOCALIZER_CONFIG", console_svc)

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for required_topic in (
            "V-XN-3.1",
            "V-XN-3.0",
            "stored_traces: 0",
            "chmod 600",
            "ha_webhook",
            "Real-Hardware Acceptance Test Checklist",
            "Roll Back from VEX 3.1 to Production VEX 3.0",
            "Phase 6A",
            "Phase 6B",
        ):
            self.assertIn(required_topic, readme, f"README missing required section/topic: {required_topic}")

    def test_repository_security_and_artifact_hygiene_audit(self) -> None:
        global_forbidden_patterns = [
            re.compile(r"echo_dot_\d+_[a-f0-9]{4,}", re.IGNORECASE),
            re.compile(r"assist_satellite\.echo_dot_[a-z0-9_]+", re.IGNORECASE),
            re.compile(r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"),  # JWT / HA Long-Lived Token
        ]
        # Synthetic RFC1918 IPs may appear in auth unit-test fixtures (testing LAN 403 rejection),
        # but must NEVER appear in production code, deployment templates, or documentation.
        non_test_ip_patterns = [
            re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"),
            re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
            re.compile(r"\b172\.(1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}\b"),
        ]
        forbidden_filenames = {
            "status.json",
            "awareness_state.json",
            "vocalizer.json",
            "ha_token",
            "ha_vocalizer_secret",
            "ha_vocalizer_token",
            "command_token",
        }

        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if ".git" in path.parts or "__pycache__" in path.parts:
                continue
            rel = str(path.relative_to(REPO_ROOT))
            self.assertNotIn(
                path.name,
                forbidden_filenames,
                f"Forbidden runtime/secret file found in repo: {rel}",
            )
            self.assertNotIn(
                path.suffix.lower(),
                {".db", ".sqlite", ".sqlite3"},
                f"Unexpected persistent database file found in repo: {rel}",
            )
            # Skip binary files if any
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            # Exclude this test file's own regex pattern definitions from pattern matching
            if path.resolve() == Path(__file__).resolve():
                continue
            patterns = list(global_forbidden_patterns)
            # Enforce zero RFC1918 LAN IPs across all VEX 3.x code, deploy templates, vex2.py, and README
            # (leaving legacy untouched vex2/ha_monitor/monitor.py and synthetic auth test fixtures alone)
            if rel.startswith("vex3/") or rel in ("README.md", "vex2/vex2.py"):
                patterns.extend(non_test_ip_patterns)
            for pat in patterns:
                match = pat.search(content)
                self.assertIsNone(
                    match,
                    f"Sensitive pattern {pat.pattern!r} matched in {rel}: {match.group(0) if match else ''}",
                )


if __name__ == "__main__":
    unittest.main()
