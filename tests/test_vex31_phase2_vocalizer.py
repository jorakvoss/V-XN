"""VEX 3.1 Phase 2 unit & mocked-HA tests for the Restricted Vocalizer Adapter."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vex3.vocalizer import (
    RestrictedVocalizer,
    VocalizerConfig,
    load_vocalizer_config,
    validate_vocalizer_config,
)


def _wait_terminal(
    voc: RestrictedVocalizer, req_id: str, timeout_s: float = 2.0
) -> dict:
    deadline = time.monotonic() + timeout_s
    rec = voc.get_request_status(req_id)
    while time.monotonic() < deadline:
        rec = voc.get_request_status(req_id)
        if rec and rec["status"] not in ("QUEUED", "DISPATCHING"):
            return rec
        time.sleep(0.01)
    assert rec is not None
    return rec


class TestVex31VocalizerPhase2(unittest.TestCase):
    def test_config_validation_and_external_loading(self) -> None:
        # Missing config cleanly disables with zero threads spawned
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "no_vocalizer.json"
            voc = RestrictedVocalizer(config_path=missing)
            self.assertFalse(voc.enabled)
            self.assertIsNone(voc._worker)
            st = voc.get_status()
            self.assertEqual(st["state"], "DISABLED")
            self.assertFalse(st["default_speak_on"])

            # Load valid ha_webhook config from external file
            cfg_file = Path(td) / "vocalizer.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "transport": "ha_webhook",
                        "ha_url": "http://127.0.0.1:8123",
                        "webhook_id": "vex_test_webhook_0123456789",
                        "preannounce": False,
                    }
                ),
                encoding="utf-8",
            )
            cfg, err = load_vocalizer_config(cfg_file)
            self.assertTrue(cfg.enabled)
            self.assertIsNone(err)

            # VEX_ENABLE_SPEECH=false overrides config
            with mock.patch.dict(os.environ, {"VEX_ENABLE_SPEECH": "false"}):
                cfg_off, _ = load_vocalizer_config(cfg_file)
                self.assertFalse(cfg_off.enabled)

        # Reject dangerous non-satellite domains in ha_service transport
        for bad_entity in ("light.office", "lock.front_door", "switch.power", "script.reboot"):
            ok, _ = validate_vocalizer_config(
                VocalizerConfig(
                    enabled=True,
                    transport="ha_service",
                    ha_url="http://127.0.0.1:8123",
                    satellite_entity_id=bad_entity,
                    preannounce=False,
                )
            )
            self.assertFalse(ok, f"Should reject non-satellite entity: {bad_entity}")

        # Reject preannounce=True
        ok_pre, _ = validate_vocalizer_config(
            VocalizerConfig(
                enabled=True,
                transport="ha_webhook",
                ha_url="http://127.0.0.1:8123",
                webhook_id="vex_test_webhook_0123456789",
                preannounce=True,
            )
        )
        self.assertFalse(ok_pre)

    def test_preferred_ha_webhook_transport_against_local_mock_http_server(self) -> None:
        received: list[dict] = []

        class _MockHAHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append({"path": self.path, "body": body})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

        server = HTTPServer(("127.0.0.1", 0), _MockHAHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        cfg = VocalizerConfig(
            enabled=True,
            transport="ha_webhook",
            ha_url=f"http://127.0.0.1:{port}",
            webhook_id="vex_webhook_secret_id_9999",
            min_interval_seconds=1.0,
        )
        voc = RestrictedVocalizer(config=cfg, secret="shared-test-secret")
        try:
            res = voc.submit("Core is 49 degrees Celsius.")
            self.assertEqual(res["status"], "QUEUED")
            done = _wait_terminal(voc, res["request_id"])
            # Honest status: accepted by HA, NOT verified playback completion
            self.assertEqual(done["status"], "ACCEPTED_BY_HA")
            self.assertFalse(done["playback_confirmed"])
            self.assertEqual(done["http_status"], 200)

            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["path"], "/api/webhook/vex_webhook_secret_id_9999")
            self.assertEqual(received[0]["body"]["message"], "Core is 49 degrees Celsius.")
            self.assertEqual(received[0]["body"]["secret"], "shared-test-secret")
            # Webhook mode NEVER sends entity_id (target enforced on HA side!)
            self.assertNotIn("entity_id", received[0]["body"])

            # Status summary must NEVER leak secret, webhook_id, or URL
            st_json = json.dumps(voc.get_status())
            self.assertNotIn("shared-test-secret", st_json)
            self.assertNotIn("vex_webhook_secret_id_9999", st_json)
        finally:
            voc.shutdown()
            server.shutdown()
            server.server_close()

    def test_optional_ha_service_transport_enforces_announce_and_preannounce_false(self) -> None:
        calls: list[tuple[str, dict, dict]] = []

        def fake_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            calls.append((url, headers, json.loads(body.decode("utf-8"))))
            return 200, "[]"

        cfg = VocalizerConfig(
            enabled=True,
            transport="ha_service",
            ha_url="http://127.0.0.1:8123",
            satellite_entity_id="assist_satellite.mock_echo_dot",
            preannounce=False,
        )
        voc = RestrictedVocalizer(config=cfg, token="dedicated-token", http_sender=fake_sender)
        try:
            res = voc.submit("Systems nominal.")
            done = _wait_terminal(voc, res["request_id"])
            self.assertEqual(done["status"], "ACCEPTED_BY_HA")
            self.assertFalse(done["playback_confirmed"])
            self.assertEqual(len(calls), 1)
            url, headers, payload = calls[0]
            self.assertEqual(url, "http://127.0.0.1:8123/api/services/assist_satellite/announce")
            self.assertEqual(headers["Authorization"], "Bearer dedicated-token")
            self.assertEqual(payload["entity_id"], "assist_satellite.mock_echo_dot")
            self.assertIs(payload["preannounce"], False)
        finally:
            voc.shutdown()

    def test_policy_gates_sim_overnight_muted_and_voice_pipeline(self) -> None:
        calls: list[str] = []

        def fake_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            calls.append(url)
            return 200, ""

        cfg = VocalizerConfig(
            enabled=True,
            transport="ha_webhook",
            ha_url="http://127.0.0.1:8123",
            webhook_id="vex_policy_test_webhook_01",
        )
        voc = RestrictedVocalizer(config=cfg, http_sender=fake_sender)
        try:
            r_sim = voc.submit("Sim reply", simulated=True)
            r_night = voc.submit("Night reply", overnight_standby=True)
            r_mute = voc.submit("Muted reply", speak_requested=False)
            r_voice = voc.submit("Voice reply", source="voice_assist")

            self.assertEqual(r_sim["status"], "SKIPPED_SIMULATION")
            self.assertEqual(r_night["status"], "SUPPRESSED_OVERNIGHT")
            self.assertEqual(r_mute["status"], "USER_MUTED")
            self.assertEqual(r_voice["status"], "VOICE_PIPELINE_HANDLES_TTS")
            self.assertEqual(voc.get_status(overnight_standby=True)["state"], "OVERNIGHT_MUTED")
            self.assertEqual(voc.get_status(simulated=True)["state"], "SIMULATED_MUTED")
            # Zero HTTP calls made for any suppressed policy
            time.sleep(0.05)
            self.assertEqual(calls, [])
        finally:
            voc.shutdown()

    def test_ambiguous_timeout_no_retry_and_duplicate_suppression(self) -> None:
        call_count = 0

        def timeout_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            nonlocal call_count
            call_count += 1
            raise socket.timeout("timed out")

        now_val = [100.0]
        cfg = VocalizerConfig(
            enabled=True,
            transport="ha_webhook",
            ha_url="http://127.0.0.1:8123",
            webhook_id="vex_timeout_test_webhook_1",
            timeout_seconds=1.0,
            min_interval_seconds=1.0,
            ambiguous_cooldown_seconds=10.0,
            dedupe_window_seconds=15.0,
        )
        voc = RestrictedVocalizer(config=cfg, http_sender=timeout_sender, clock=lambda: now_val[0])
        try:
            r1 = voc.submit("All systems nominal.", request_id="req_fixed_01")
            done = _wait_terminal(voc, r1["request_id"])
            self.assertEqual(done["status"], "TIMEOUT_AMBIGUOUS")
            self.assertFalse(done["playback_confirmed"])
            # Must NEVER auto-retry after an ambiguous timeout!
            self.assertEqual(call_count, 1)

            # Same request_id suppressed as duplicate
            r_dup_id = voc.submit("Different text", request_id="req_fixed_01")
            self.assertEqual(r_dup_id["status"], "DUPLICATE_SUPPRESSED")

            # Identical text suppressed even with a new request_id
            r_dup_msg = voc.submit("All systems nominal.", request_id="req_fixed_02")
            self.assertEqual(r_dup_msg["status"], "DUPLICATE_SUPPRESSED")

            # Different text still rate-limited during extended post-timeout cooldown
            now_val[0] = 105.0
            r_cool = voc.submit("A brand new reply.", request_id="req_fixed_03")
            self.assertEqual(r_cool["status"], "RATE_LIMITED")
            self.assertEqual(call_count, 1)
        finally:
            voc.shutdown()

    def test_bounded_queue_expiration_rate_limit_and_unavailable_recovery(self) -> None:
        gate = threading.Event()
        fail_first = [True]
        sent: list[str] = []

        def controlled_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            msg = json.loads(body.decode("utf-8"))["message"]
            gate.wait(timeout=2.0)
            sent.append(msg)
            if fail_first[0]:
                fail_first[0] = False
                raise urllib.error.URLError("Connection refused")
            return 200, "ok"

        now_mono = [500.0]
        now_utc = [datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc)]
        cfg = VocalizerConfig(
            enabled=True,
            transport="ha_webhook",
            ha_url="http://127.0.0.1:8123",
            webhook_id="vex_queue_test_webhook_01",
            min_interval_seconds=1.0,
            max_per_minute=2,
            dedupe_window_seconds=2.0,
        )
        voc = RestrictedVocalizer(
            config=cfg,
            http_sender=controlled_sender,
            queue_maxsize=1,
            clock=lambda: now_mono[0],
            now_utc=lambda: now_utc[0],
        )
        try:
            # First request enters worker and blocks on `gate`
            r1 = voc.submit("Message one", ttl_seconds=10.0)
            self.assertEqual(r1["status"], "QUEUED")
            time.sleep(0.05)

            # Second fills the 1-slot queue (short TTL so we can expire it before dispatch!)
            now_mono[0] = 502.0
            r2 = voc.submit("Message two expires", ttl_seconds=1.0)
            self.assertEqual(r2["status"], "QUEUED")

            # Third hits per-minute rate limit (max_per_minute=2)
            now_mono[0] = 504.0
            r3 = voc.submit("Message three limited")
            self.assertEqual(r3["status"], "RATE_LIMITED")

            # Advance UTC clock so r2 is expired before worker picks it up, then release gate
            now_utc[0] = now_utc[0] + timedelta(seconds=5)
            gate.set()

            d1 = _wait_terminal(voc, r1["request_id"])
            d2 = _wait_terminal(voc, r2["request_id"])
            self.assertEqual(d1["status"], "UNAVAILABLE")
            self.assertEqual(d2["status"], "EXPIRED")
            # r2 expired before dispatch -> never sent over HTTP!
            self.assertEqual(sent, ["Message one"])

            # After 60s window clears, endpoint recovery succeeds cleanly
            now_mono[0] = 570.0
            r4 = voc.submit("Recovered message")
            d4 = _wait_terminal(voc, r4["request_id"])
            self.assertEqual(d4["status"], "ACCEPTED_BY_HA")
        finally:
            gate.set()
            voc.shutdown()

    def test_deploy_templates_contain_zero_real_secrets_or_entity_ids(self) -> None:
        for rel in (
            "vex3/deploy/vocalizer.example.json",
            "vex3/deploy/ha_vocalizer_automation.example.yaml",
        ):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("3d817c", text)
            self.assertNotIn("192.168.", text)
            self.assertIn("preannounce", text)


if __name__ == "__main__":
    unittest.main()
